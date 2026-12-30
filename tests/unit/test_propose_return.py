"""The return proposal shows a confirmation screen only for an order the shop
would take back; otherwise the model gets the reason (001 D26)."""

from __future__ import annotations

import json

import pytest

from app.agent.tools import PROPOSE_RETURN
from evals.fake_llm import ScriptedLLM, call, last_tool_json, say
from evals.fake_shop import FakeShop, make_token
from tests.helpers import chat, running_app


def _propose(order_id: int, item_id: int, quantity: int = 1) -> dict:
    return {"order_id": order_id, "items": [{"order_item_id": item_id, "quantity": quantity}], "reason": "change_of_mind"}


async def _run(tmp_path, shop: FakeShop, args: dict) -> tuple[list[str], dict | None]:
    llm = ScriptedLLM([call(PROPOSE_RETURN, args), lambda m: say(json.dumps(last_tool_json(m), ensure_ascii=False))])
    async with running_app(tmp_path, llm, shop=shop) as (client, _):
        _, events = await chat(client, make_token(1), "반품")
    names = [n for n, _ in events]
    answer = next((d["text"] for n, d in events if n == "message"), None)
    return names, json.loads(answer) if answer else None


@pytest.mark.parametrize(
    ("order_id", "item_id", "status_shown"),
    [(102, 1002, "배송중"), (104, 1005, "결제완료")],
)
async def test_order_not_delivered_gets_reason_not_confirmation(tmp_path, order_id, item_id, status_shown):
    shop = FakeShop.with_two_customers()
    names, result = await _run(tmp_path, shop, _propose(order_id, item_id))
    assert "confirm_required" not in names
    assert result["error"] == "not_returnable" and status_shown in result["message"]
    assert shop.creates() == 0


async def test_order_with_open_return_gets_reason_with_its_number(tmp_path):
    shop = FakeShop.with_two_customers()
    names, result = await _run(tmp_path, shop, _propose(103, 1003))
    assert "confirm_required" not in names
    assert result["error"] == "not_returnable"
    assert shop.returns_of(1)[0]["return_number"] in result["message"]


async def test_quantity_above_ordered_gets_reason(tmp_path):
    # Order 104's film was ordered twice; make the order delivered to reach the check
    shop = FakeShop.with_two_customers()
    shop.orders[104]["status"] = "delivered"
    names, result = await _run(tmp_path, shop, _propose(104, 1005, quantity=3))
    assert "confirm_required" not in names and result["error"] == "not_returnable"


async def test_part_of_ordered_quantity_is_proposed(tmp_path):
    shop = FakeShop.with_two_customers()
    shop.orders[104]["status"] = "delivered"
    names, _ = await _run(tmp_path, shop, _propose(104, 1005, quantity=1))
    assert "confirm_required" in names


async def _events(tmp_path, args: dict, text: str = "") -> list[tuple[str, dict]]:
    reply = call(PROPOSE_RETURN, args)
    reply.content = text
    llm = ScriptedLLM([reply, say("반품할 수 없습니다.")])
    async with running_app(tmp_path, llm, shop=FakeShop.with_two_customers()) as (client, _):
        _, events = await chat(client, make_token(1), "반품하고 환불은 카드로")
    return [(n, d) for n, d in events if n in ("message", "confirm_required")]


NOTE = "환불 수단은 이 채팅에서 확인할 수 없습니다."


async def test_answer_to_the_other_request_comes_before_the_confirmation(tmp_path):
    events = await _events(tmp_path, _propose(101, 1001) | {"other_answer": NOTE})
    assert [n for n, _ in events] == ["message", "confirm_required"]
    assert events[0][1]["text"] == NOTE
    assert "other_answer" not in events[1][1]["proposal"]


async def test_text_beside_the_proposal_is_not_sent_twice(tmp_path):
    events = await _events(tmp_path, _propose(101, 1001) | {"other_answer": NOTE}, text=NOTE)
    assert [n for n, _ in events] == ["message", "confirm_required"]


async def test_no_confirmation_leaves_the_answer_to_the_model(tmp_path):
    # Not returnable: the model writes the whole answer next, so nothing is said twice
    events = await _events(tmp_path, _propose(102, 1002) | {"other_answer": NOTE})
    assert [d["text"] for _, d in events] == ["반품할 수 없습니다."]


async def test_return_list_unreadable_leaves_decision_to_shop(tmp_path):
    # The open-return check cannot run: the proposal is shown, the shop decides on submit
    shop = FakeShop.with_two_customers()
    shop.list_failures = ["500"]
    names, _ = await _run(tmp_path, shop, _propose(101, 1001))
    assert "confirm_required" in names

"""The agent's tools: four reads and one return proposal (001 D4).

Each tool calls the shop with the token of the customer in this run, taken from
the LangGraph runtime context (001 D18: ``config`` would be written to the
checkpoint file, the runtime context is not). What a tool returns goes to
Gemini, so it is already cut down to the allow-listed fields (001 D17).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from app.shop_client import ShopClient, ShopError
from app.store import Store

PROPOSE_RETURN = "propose_return"
# A second propose_return in the same model reply is held back (001 D32).
ONE_AT_A_TIME = "one_at_a_time"
REFUND_ACCOUNT_FIELDS = (
    "refund_account_bank",
    "refund_account_number",
    "refund_account_holder",
)
REASON_LABELS = {
    "change_of_mind": "단순변심",
    "defective": "상품불량",
    "wrong_product": "오배송",
    "description_mismatch": "상세페이지와 다름",
    "size_issue": "사이즈 문제",
    "other": "기타",
}
# Shown as the "step" event while a tool runs (001 D7).
STEP_LABELS = {
    "list_orders": "주문 목록 조회 중",
    "get_order": "주문 상세 조회 중",
    "list_returns": "반품 목록 조회 중",
    "get_return": "반품 상세 조회 중",
    PROPOSE_RETURN: "반품 신청 내용 준비 중",
}


@dataclass
class AgentContext:
    """Per-run values. Never part of the graph state or config."""

    token: str
    customer_id: int
    thread_id: str
    shop: ShopClient
    store: Store


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def _shop_error_text(exc: ShopError) -> str:
    if exc.kind == "not_found":
        return _dump({"error": "not_found", "message": "해당 번호를 찾을 수 없습니다."})
    if exc.kind == "unauthorized":
        return _dump({"error": "unauthorized", "message": "로그인이 만료되었습니다."})
    if exc.kind == "rejected":
        return _dump({"error": "rejected", "message": exc.message})
    return _dump(
        {"error": "shop_unavailable", "message": "쇼핑몰이 응답하지 않습니다."}
    )


@tool
async def list_orders(runtime: ToolRuntime[AgentContext]) -> str:
    """고객의 주문 목록(최근순)을 가져온다. 주문 번호(id), 상태, 금액, 주문일, 항목 수가 있다.
    상품 이름은 없으니 상품은 get_order로 확인한다."""
    ctx = runtime.context
    try:
        return _dump(await ctx.shop.list_orders(ctx.token))
    except ShopError as exc:
        return _shop_error_text(exc)


@tool
async def get_order(order_id: int, runtime: ToolRuntime[AgentContext]) -> str:
    """주문 하나의 상세를 가져온다. 상태와 주문 항목(order_items의 id, 상품명, 수량)이 있다."""
    ctx = runtime.context
    try:
        return _dump(await ctx.shop.get_order(ctx.token, order_id))
    except ShopError as exc:
        return _shop_error_text(exc)


@tool
async def list_returns(
    runtime: ToolRuntime[AgentContext],
    status: Literal[
        "requested", "approved", "rejected", "shipping", "received", "completed"
    ]
    | None = None,
) -> str:
    """고객의 반품(교환, 환불) 신청 목록을 가져온다. status를 주면 그 상태만."""
    ctx = runtime.context
    try:
        return _dump(await ctx.shop.list_returns(ctx.token, status))
    except ShopError as exc:
        return _shop_error_text(exc)


@tool
async def get_return(return_id: int, runtime: ToolRuntime[AgentContext]) -> str:
    """반품 신청 하나의 상세(상태, 환불 금액, 거절 사유, 항목)를 가져온다."""
    ctx = runtime.context
    try:
        return _dump(await ctx.shop.get_return(ctx.token, return_id))
    except ShopError as exc:
        return _shop_error_text(exc)


class ReturnItem(BaseModel):
    order_item_id: int = Field(description="get_order 결과의 order_items[].id")
    quantity: int = Field(ge=1, description="반품할 수량")


class ProposeReturnArgs(BaseModel):
    order_id: int = Field(description="반품할 주문 번호(id)")
    items: list[ReturnItem] = Field(min_length=1, description="반품할 주문 항목과 수량")
    reason: Literal[
        "change_of_mind",
        "defective",
        "wrong_product",
        "description_mismatch",
        "size_issue",
        "other",
    ] = Field(description="반품 사유")
    reason_detail: str = Field(
        default="", max_length=200, description="고객이 말한 사유 요약"
    )
    other_answer: str = Field(
        default="",
        description="고객이 반품과 함께 말한 다른 요청이나 조건(환불 수단, 일정, 다른 주문 등)에 대한 답. "
        "조회한 결과로만 쓰고, 환불 수단이나 일정처럼 알 수 없는 것은 확인할 수 없다고 쓴다. 고객이 말한 대로 "
        "된다고 약속하지 않는다. 확인 화면 앞에 고객에게 그대로 보인다. 반품 말고 말한 것이 없으면 비운다.",
    )


@tool(PROPOSE_RETURN, args_schema=ProposeReturnArgs)
async def propose_return(
    order_id: int,
    items: list[ReturnItem],
    reason: str,
    runtime: ToolRuntime[AgentContext],
    reason_detail: str = "",
    other_answer: str = "",
) -> str:
    """고객이 반품(환불)하겠다고 하거나 자기 상품이 반품되는지 물을 때 부른다. 반품 방법이나
    조건만 묻는 질문에는 부르지 않는다. 반품할 수 있는 주문이면
    신청 내용을 고객에게 보여 주고 확인을 받고, 아니면 그 이유를 돌려준다(not_returnable).
    이 도구는 신청하지 않는다. 고객이 확인 화면에서 환불 계좌를 넣고 확인하면 서버가 신청한다.
    계좌 정보는 대화로 묻지 않는다."""
    ctx = runtime.context
    tool_call_id = runtime.tool_call_id or ""
    if not _first_proposal_in_reply(runtime.state, tool_call_id):
        return _dump(
            {
                "error": ONE_AT_A_TIME,
                "message": "반품 제안은 한 번에 하나씩 합니다. 앞의 반품 확인이 끝난 뒤 다시 요청해 주세요.",
            }
        )
    confirmation = await ctx.store.find_confirmation(ctx.thread_id, tool_call_id)
    if confirmation is None:
        # Runs once per tool call: on resume the tool reruns from the top (001 D19).
        try:
            order = await ctx.shop.get_order(ctx.token, order_id)
        except ShopError as exc:
            return _shop_error_text(exc)
        names = {i["id"]: i.get("product_name") for i in order.get("order_items", [])}
        items = _merge_lines(items)
        unknown = [i.order_item_id for i in items if i.order_item_id not in names]
        if unknown:
            return _dump(
                {
                    "error": "unknown_item",
                    "message": f"주문 {order_id}에 없는 항목입니다: {unknown}",
                }
            )
        blocked = await _not_returnable(ctx, order, items)
        if blocked is not None:
            return _dump({"error": "not_returnable", "message": blocked})
        proposal = {
            "order_id": order_id,
            "items": [
                {
                    "order_item_id": i.order_item_id,
                    "product_name": names[i.order_item_id],
                    "quantity": i.quantity,
                }
                for i in items
            ],
            "reason": reason,
            "reason_display": REASON_LABELS.get(reason, reason),
            "reason_detail": reason_detail,
        }
        confirmation = await ctx.store.get_or_create_confirmation(
            ctx.thread_id, ctx.customer_id, tool_call_id, order_id, proposal
        )
    outcome = interrupt(
        {
            "confirmation_id": confirmation.confirmation_id,
            "proposal": confirmation.proposal,
            "required_fields": list(REFUND_ACCOUNT_FIELDS),
        }
    )
    return _dump(outcome)


def _first_proposal_in_reply(state: Any, tool_call_id: str) -> bool:
    """True unless an earlier propose_return sits in the same model reply.

    One reply with two proposals would surface one confirmation screen and
    resume both tool calls with its answer (001 D32, found by /verify).
    """
    messages = state.get("messages", []) if isinstance(state, dict) else getattr(state, "messages", [])
    for message in reversed(messages):
        calls = getattr(message, "tool_calls", None)
        if not calls or not any(c.get("id") == tool_call_id for c in calls):
            continue
        first = next(c for c in calls if c.get("name") == PROPOSE_RETURN)
        return first.get("id") == tool_call_id
    return True


def _merge_lines(items: list[ReturnItem]) -> list[ReturnItem]:
    """One line per order item, quantities added up.

    The model may list an item twice; the quantity check must see the total
    (001 D26), and the shop answers 500 to a return that lists one item twice
    (measured 2026-12-20, ``probes/results/shop_duplicate_item_return_run1.json``).
    """
    totals: dict[int, int] = {}
    for item in items:
        totals[item.order_item_id] = totals.get(item.order_item_id, 0) + item.quantity
    return [ReturnItem(order_item_id=i, quantity=q) for i, q in totals.items()]


async def _not_returnable(ctx: AgentContext, order: dict[str, Any], items: list[ReturnItem]) -> str | None:
    """Why the shop would refuse this return, from facts its own responses show (001 D26).

    Checked here: the order is not delivered, it already has a return in
    progress, a quantity is larger than ordered. Left to the shop at
    submission (001 D10): the return period and quantities already returned,
    which are policy the agent would otherwise copy.
    """
    if order.get("status") != "delivered":
        shown = order.get("status_display") or order.get("status")
        return f"배송 완료된 주문만 반품할 수 있습니다. 주문 {order['id']}은 지금 '{shown}' 상태입니다."
    ordered = {i["id"]: int(i.get("quantity") or 0) for i in order.get("order_items", [])}
    over = [i.order_item_id for i in items if i.quantity > ordered.get(i.order_item_id, 0)]
    if over:
        return f"주문한 수량보다 많이 반품할 수 없습니다: 항목 {over}"
    try:
        open_return = await ctx.shop.find_open_return(ctx.token, int(order["id"]))
    except ShopError:
        return None  # cannot look: the shop decides at submission
    if open_return is not None:
        return f"이 주문은 이미 반품이 접수되어 처리 중입니다(반품 번호 {open_return.return_number})."
    return None


READ_TOOLS = [list_orders, get_order, list_returns, get_return]
ALL_TOOLS = [*READ_TOOLS, propose_return]

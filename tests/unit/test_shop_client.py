"""ShopClient: the allow-list of fields handed to Gemini (001 D17), error kinds, the customer token."""

from __future__ import annotations

import httpx
import pytest

from app.shop_client import (
    ORDER_DETAIL_FIELDS,
    ORDER_ITEM_FIELDS,
    RETURN_DETAIL_FIELDS,
    ShopClient,
    ShopError,
    safe_order_detail,
    safe_return_detail,
)
from evals.fake_shop import FakeShop, make_token

# Keys of the real shop's responses, measured 2026-12-20 against the local stack.
REAL_ORDER_DETAIL_KEYS = [
    "additional_shipping_fee", "can_cancel", "created_at", "earned_points", "final_amount", "id",
    "is_free_shipping", "order_items", "order_memo", "payment_method", "shipping_address",
    "shipping_address_detail", "shipping_fee", "shipping_name", "shipping_phone",
    "shipping_postal_code", "status", "status_display", "total_amount", "total_shipping_fee",
    "updated_at", "used_points", "user", "user_username",
]  # fmt: skip
REAL_ORDER_ITEM_KEYS = [
    "id",
    "price",
    "product",
    "product_info",
    "product_name",
    "quantity",
    "subtotal",
]
REAL_RETURN_DETAIL_KEYS = [
    "approved_at", "can_cancel", "can_update_tracking", "completed_at", "created_at",
    "exchange_product_info", "exchange_shipping_company", "exchange_tracking_number", "id",
    "order_info", "reason", "reason_detail", "reason_display", "refund_account_bank",
    "refund_account_holder", "refund_account_number", "refund_amount", "refund_method",
    "rejected_reason", "return_items", "return_number", "return_shipping_company",
    "return_shipping_fee", "return_tracking_number", "status", "status_display", "type",
    "type_display", "updated_at",
]  # fmt: skip
PERSONAL_KEYS = {
    "shipping_name", "shipping_phone", "shipping_address", "shipping_address_detail",
    "shipping_postal_code", "order_memo", "user", "user_username", "refund_account_bank",
    "refund_account_holder", "refund_account_number", "reason_detail",
}  # fmt: skip


def test_safe_order_detail_real_shop_keys_keeps_only_allow_listed_fields():
    # Given every key the real shop returns, each with a recognizable value
    raw = {key: f"<{key}>" for key in REAL_ORDER_DETAIL_KEYS}
    raw["order_items"] = [{key: f"<{key}>" for key in REAL_ORDER_ITEM_KEYS}]
    # When
    out = safe_order_detail(raw)
    # Then nothing personal survives and only listed keys remain
    assert set(out) - {"order_items"} <= set(ORDER_DETAIL_FIELDS)
    assert not set(out) & PERSONAL_KEYS
    assert set(out["order_items"][0]) <= set(ORDER_ITEM_FIELDS)
    assert out["status"] == "<status>"
    assert out["order_items"][0]["product_name"] == "<product_name>"


def test_safe_return_detail_real_shop_keys_drops_refund_account_and_free_text():
    raw = {key: f"<{key}>" for key in REAL_RETURN_DETAIL_KEYS}
    raw["order_info"] = {
        "id": 7,
        "order_number": "20261220000007",
        "total_amount": "1",
        "created_at": "x",
    }
    raw["return_items"] = [
        {
            "id": 1,
            "product_name": "p",
            "product_price": "1",
            "quantity": 1,
            "subtotal": "1",
        }
    ]
    out = safe_return_detail(raw)
    assert set(out) - {"order", "return_items"} <= set(RETURN_DETAIL_FIELDS)
    assert not set(out) & PERSONAL_KEYS
    assert out["order"] == {"id": 7, "order_number": "20261220000007"}
    assert "<refund_account_number>" not in str(out)


def _client(handler) -> ShopClient:
    return ShopClient("http://shop.test", 0.3, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    ("response", "kind", "message"),
    [
        (httpx.Response(401, json={"detail": "x"}), "unauthorized", None),
        (httpx.Response(404, json={"detail": "x"}), "not_found", None),
        (
            httpx.Response(
                400, json={"non_field_errors": ["이미 처리 중인 교환/환불이 있습니다."]}
            ),
            "rejected",
            "이미 처리 중인 교환/환불이 있습니다.",
        ),
        (
            httpx.Response(
                400, json={"reason_detail": ["이 필드는 blank일 수 없습니다."]}
            ),
            "rejected",
            "이 필드는 blank일 수 없습니다.",
        ),
        (
            httpx.Response(400, json=["보유 포인트가 부족합니다."]),
            "rejected",
            "보유 포인트가 부족합니다.",
        ),
        (httpx.Response(500, text="<html>IntegrityError</html>"), "uncertain", None),
        (httpx.Response(503, text="busy"), "uncertain", None),
    ],
)
async def test_request_shop_status_maps_to_error_kind(response, kind, message):
    client = _client(lambda request: response)
    with pytest.raises(ShopError) as info:
        await client.get_order("tok", 1)
    assert info.value.kind == kind
    if message is not None:
        assert info.value.message == message


@pytest.mark.parametrize(
    "exc",
    [httpx.ReadTimeout("t"), httpx.ConnectTimeout("t"), httpx.ConnectError("refused")],
)
async def test_request_transport_failure_is_uncertain(exc):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    with pytest.raises(ShopError) as info:
        await _client(handler).list_orders("tok")
    assert info.value.kind == "uncertain"
    assert info.value.status is None


async def test_every_call_carries_the_customer_token_and_nothing_else():
    # Given a shop that records the headers it receives
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"id": 5, "address": "secret"})

    client = _client(handler)
    # When
    customer = await client.customer_id("customer-token")
    # Then the agent sent the customer's own token and kept only the id
    assert seen == ["Bearer customer-token"]
    assert customer == 5


async def test_find_open_return_matches_order_through_return_detail():
    # Given customer 1 has an open return on order 103 only
    shop = FakeShop.with_two_customers()
    client = ShopClient("http://shop.test", 0.3, transport=shop.transport())
    token = make_token(1)
    # When / Then
    found = await client.find_open_return(token, 103)
    assert found is not None and found.return_number.startswith("RET")
    assert await client.find_open_return(token, 101) is None


async def test_find_open_return_ignores_finished_returns():
    shop = FakeShop.with_two_customers()
    for ret in shop.returns.values():
        ret["status"] = "completed"
    client = ShopClient("http://shop.test", 0.3, transport=shop.transport())
    assert await client.find_open_return(make_token(1), 103) is None

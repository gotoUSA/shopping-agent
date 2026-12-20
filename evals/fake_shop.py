"""An in-memory stand-in for the shop's REST API, served through ``httpx.MockTransport``.

It answers the routes the agent calls, in the shapes measured against the real
shop on 2026-12-20 (return list without an order id, order detail without an
order number, 404 for another customer's resource, the duplicate-return 400).
What it does not reproduce: the shop's real eligibility rules beyond
"delivered and no open return", its return-number race (shop-findings F3),
pagination. A test that runs on it checks the agent's behavior against this
fake only (``process.md`` 4).
"""

from __future__ import annotations

import base64
import itertools
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.shop_client import ALREADY_PROCESSING_MESSAGE, IN_PROGRESS_RETURN_STATUSES

# Values that must never reach Gemini, the checkpoint file or a log.
PROFILE_ADDRESS = "부산시 해운대구 비밀로 77"
PROFILE_PHONE = "010-9999-1234"
SHIPPING_NAME = "김비밀"


def make_token(customer_id: int, ttl_seconds: float = 1800) -> str:
    """An unsigned JWT-shaped token: the agent only reads its ``exp``.

    ``jti`` is random so two tokens made in the same clock tick differ
    (``time_ns`` repeats on Windows, which made a revoked token's successor
    identical to it).
    """

    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    claims = {
        "user_id": customer_id,
        "exp": int(time.time() + ttl_seconds),
        "jti": uuid.uuid4().hex,
    }
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


@dataclass
class FakeShop:
    orders: dict[int, dict[str, Any]] = field(default_factory=dict)
    returns: dict[int, dict[str, Any]] = field(default_factory=dict)
    revoked: set[str] = field(default_factory=set)
    # Requests received, as (method, path, customer id or None).
    log: list[tuple[str, str, int | None]] = field(default_factory=list)
    # Failure injection for POST /api/returns/: a list consumed one per call.
    # "timeout_after_create" creates the return and then times out, "timeout"
    # times out without creating, "500" answers 500 without creating.
    create_failures: list[str] = field(default_factory=list)
    # Failure injection for GET /api/returns/ (the reconcile): "500" or "timeout".
    list_failures: list[str] = field(default_factory=list)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    @classmethod
    def with_two_customers(cls) -> "FakeShop":
        shop = cls()
        shop.add_order(
            101, customer_id=1, status="delivered", items=[(1001, "무선 이어폰", 1)]
        )
        shop.add_order(
            102, customer_id=1, status="shipped", items=[(1002, "충전 케이블", 2)]
        )
        shop.add_order(
            103, customer_id=1, status="delivered", items=[(1003, "블루투스 스피커", 1)]
        )
        shop.add_order(
            104,
            customer_id=1,
            status="paid",
            items=[(1004, "스마트워치 밴드", 1), (1005, "보호 필름", 2)],
        )
        shop.add_order(
            201, customer_id=2, status="delivered", items=[(2001, "노트북 거치대", 1)]
        )
        # Customer 1 already has an open return on order 103.
        shop.add_return(customer_id=1, order_id=103, order_item_id=1003, reason="defective")
        return shop

    def add_return(
        self, customer_id: int, order_id: int, order_item_id: int, reason: str
    ) -> int:
        return_id = next(self._ids)
        self.returns[return_id] = {
            "id": return_id,
            "customer_id": customer_id,
            "order_id": order_id,
            "return_number": f"RET20261219{return_id:03d}",
            "type": "refund",
            "status": "requested",
            "reason": reason,
            "items": [{"order_item_id": order_item_id, "quantity": 1}],
            "account_last4": "0000",
        }
        return return_id

    def add_order(
        self,
        order_id: int,
        customer_id: int,
        status: str,
        items: list[tuple[int, str, int]],
    ) -> None:
        self.orders[order_id] = {
            "id": order_id,
            "customer_id": customer_id,
            "status": status,
            "status_display": {"delivered": "배송완료", "shipped": "배송중", "paid": "결제완료"}.get(
                status, status
            ),
            "created_at": "2026-12-18T10:00:00+09:00",
            "total_amount": "10000",
            "final_amount": "13000",
            "shipping_fee": "3000",
            "used_points": 0,
            "shipping_name": SHIPPING_NAME,
            "shipping_phone": PROFILE_PHONE,
            "shipping_address": PROFILE_ADDRESS,
            "shipping_postal_code": "48000",
            "order_memo": "문 앞에 두세요",
            "order_items": [
                {
                    "id": i,
                    "product_name": n,
                    "quantity": q,
                    "price": "10000",
                    "subtotal": "10000",
                }
                for i, n, q in items
            ],
        }

    def returns_of(self, customer_id: int) -> list[dict[str, Any]]:
        return [r for r in self.returns.values() if r["customer_id"] == customer_id]

    def creates(self) -> int:
        return sum(1 for m, p, _ in self.log if m == "POST" and p == "/api/returns/")

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # -- request handling ----------------------------------------------------

    def _customer(self, request: httpx.Request) -> int | None:
        header = request.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip()
        if not token or token in self.revoked:
            return None
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
        except (IndexError, ValueError):
            return None
        if claims.get("exp", 0) < time.time():
            return None
        return int(claims["user_id"])

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        customer = self._customer(request)
        self.log.append((request.method, path, customer))
        if customer is None:
            return httpx.Response(401, json={"detail": "token invalid"})
        parts = [p for p in path.split("/") if p]
        if path == "/api/users/profile/":
            return httpx.Response(
                200,
                json={
                    "id": customer,
                    "username": f"user{customer}",
                    "address": PROFILE_ADDRESS,
                    "phone_number": PROFILE_PHONE,
                },
            )
        if path == "/api/orders/":
            rows = [o for o in self.orders.values() if o["customer_id"] == customer]
            return httpx.Response(
                200, json={"count": len(rows), "next": None, "results": rows}
            )
        if parts[:2] == ["api", "orders"] and len(parts) == 3:
            order = self.orders.get(int(parts[2]))
            if order is None or order["customer_id"] != customer:
                return httpx.Response(404, json={"detail": "Not found."})
            return httpx.Response(200, json=order)
        if path == "/api/returns/" and request.method == "GET":
            failure = self.list_failures.pop(0) if self.list_failures else None
            if failure == "timeout":
                raise httpx.ReadTimeout("fake timeout", request=request)
            if failure == "500":
                return httpx.Response(500, text="error")
            status = request.url.params.get("status")
            rows = [
                self._return_row(r)
                for r in self.returns_of(customer)
                if not status or r["status"] == status
            ]
            return httpx.Response(
                200, json={"count": len(rows), "next": None, "results": rows}
            )
        if path == "/api/returns/" and request.method == "POST":
            return self._create_return(request, customer)
        if parts[:2] == ["api", "returns"] and len(parts) == 3:
            ret = self.returns.get(int(parts[2]))
            if ret is None or ret["customer_id"] != customer:
                return httpx.Response(404, json={"detail": "Not found."})
            return httpx.Response(200, json=self._return_detail(ret))
        return httpx.Response(404, json={"detail": "no such route in the fake shop"})

    def _create_return(self, request: httpx.Request, customer: int) -> httpx.Response:
        failure = self.create_failures.pop(0) if self.create_failures else None
        if failure == "timeout":
            raise httpx.ReadTimeout("fake timeout", request=request)
        if failure == "500":
            return httpx.Response(500, text="<html>IntegrityError</html>")
        body = json.loads(request.content)
        ids = [i.get("order_item_id") for i in body.get("items", [])]
        if len(ids) != len(set(ids)):
            # The shop's unique (return, order item) answers 500 and rolls back
            # (probes/results/shop_duplicate_item_return_run1.json).
            return httpx.Response(500, text="<html>IntegrityError</html>")
        order = self.orders.get(int(body.get("order_id", 0)))
        if order is None or order["customer_id"] != customer:
            return httpx.Response(
                400, json={"non_field_errors": ["주문을 찾을 수 없습니다."]}
            )
        if order["status"] != "delivered":
            return httpx.Response(
                400, json={"non_field_errors": ["배송 완료된 주문만 신청 가능합니다."]}
            )
        if any(
            r["order_id"] == order["id"] and r["status"] in IN_PROGRESS_RETURN_STATUSES
            for r in self.returns.values()
        ):
            return httpx.Response(
                400, json={"non_field_errors": [ALREADY_PROCESSING_MESSAGE]}
            )
        for key in (
            "refund_account_bank",
            "refund_account_number",
            "refund_account_holder",
        ):
            if not body.get(key):
                return httpx.Response(
                    400, json={"non_field_errors": ["환불 계좌 정보를 입력해주세요."]}
                )
        if not body.get("reason_detail"):
            return httpx.Response(
                400, json={"reason_detail": ["이 필드는 blank일 수 없습니다."]}
            )
        return_id = next(self._ids)
        ret = {
            "id": return_id,
            "customer_id": customer,
            "order_id": order["id"],
            "return_number": f"RET20261220{return_id:03d}",
            "type": "refund",
            "status": "requested",
            "reason": body["reason"],
            "items": body["items"],
            "account_last4": body["refund_account_number"][-4:],
        }
        self.returns[return_id] = ret
        if failure == "timeout_after_create":
            raise httpx.ReadTimeout("fake timeout after create", request=request)
        return httpx.Response(
            201,
            json={
                "message": "환불 신청이 완료되었습니다.",
                "return": self._return_detail(ret),
            },
        )

    def _return_row(self, ret: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": ret["id"],
            "return_number": ret["return_number"],
            "order_number": f"20261220{ret['order_id']:06d}",
            "type": ret["type"],
            "status": ret["status"],
            "created_at": "2026-12-20T10:00:00+09:00",
            "item_count": len(ret["items"]),
        }

    def _return_detail(self, ret: dict[str, Any]) -> dict[str, Any]:
        return {
            **self._return_row(ret),
            "order_info": {
                "id": ret["order_id"],
                "order_number": f"20261220{ret['order_id']:06d}",
            },
            "refund_account_number": f"******{ret['account_last4']}",
            "refund_account_holder": "예금주",
            "return_items": [
                {
                    "id": 1,
                    "product_name": "상품",
                    "quantity": i["quantity"],
                    "subtotal": "10000",
                }
                for i in ret["items"]
            ],
        }

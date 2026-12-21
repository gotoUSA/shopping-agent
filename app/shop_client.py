"""Calls to the shop's REST API, always with the customer's own token.

The agent never holds a shop credential of its own: every call carries the
``Authorization`` header the customer sent, so the shop's own permission checks
decide what the agent can see (001 D5). Responses handed to Gemini pass through
an allow-list of fields (001 D17): a field the shop adds later stays out until
it is listed here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

# Return statuses the shop counts as "in progress" for its duplicate check
# (shopping/services/return_service.py validate_order_for_return).
IN_PROGRESS_RETURN_STATUSES = ("requested", "approved", "shipping", "received")
# The shop's 400 message when a return is already open for the order.
ALREADY_PROCESSING_MESSAGE = "이미 처리 중인 교환/환불이 있습니다."

ORDER_LIST_FIELDS = (
    "id",
    "status",
    "status_display",
    "created_at",
    "item_count",
    "total_amount",
    "final_amount",
)
ORDER_DETAIL_FIELDS = (
    "id",
    "status",
    "status_display",
    "created_at",
    "updated_at",
    "total_amount",
    "final_amount",
    "shipping_fee",
    "used_points",
    "earned_points",
    "can_cancel",
)
ORDER_ITEM_FIELDS = ("id", "product_name", "quantity", "price", "subtotal")
RETURN_LIST_FIELDS = (
    "id",
    "return_number",
    "order_number",
    "type",
    "type_display",
    "status",
    "status_display",
    "reason",
    "reason_display",
    "item_count",
    "refund_amount",
    "created_at",
)
RETURN_DETAIL_FIELDS = (
    "id",
    "return_number",
    "type",
    "type_display",
    "status",
    "status_display",
    "reason",
    "reason_display",
    "refund_amount",
    "refund_method",
    "return_shipping_fee",
    "rejected_reason",
    "can_cancel",
    "created_at",
    "approved_at",
    "completed_at",
)
RETURN_ORDER_INFO_FIELDS = ("id", "order_number")
RETURN_ITEM_FIELDS = ("id", "product_name", "quantity", "subtotal")


def pick(data: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: data[key] for key in fields if key in data}


def safe_order_list(data: Any) -> list[dict[str, Any]]:
    return [pick(row, ORDER_LIST_FIELDS) for row in _results(data)]


def safe_order_detail(data: dict[str, Any]) -> dict[str, Any]:
    out = pick(data, ORDER_DETAIL_FIELDS)
    out["order_items"] = [
        pick(i, ORDER_ITEM_FIELDS) for i in data.get("order_items") or []
    ]
    return out


def safe_return_list(data: Any) -> list[dict[str, Any]]:
    return [pick(row, RETURN_LIST_FIELDS) for row in _results(data)]


def safe_return_detail(data: dict[str, Any]) -> dict[str, Any]:
    out = pick(data, RETURN_DETAIL_FIELDS)
    out["order"] = pick(data.get("order_info") or {}, RETURN_ORDER_INFO_FIELDS)
    out["return_items"] = [
        pick(i, RETURN_ITEM_FIELDS) for i in data.get("return_items") or []
    ]
    return out


def _results(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return data
    return list((data or {}).get("results") or [])


class ShopError(Exception):
    """A shop call that did not succeed.

    ``kind`` is one of:

    - ``unauthorized``: 401, the customer's token is missing or expired
    - ``not_found``: 404 (the shop answers 404 for another customer's resource)
    - ``rejected``: another 4xx; ``message`` is the shop's own text
    - ``uncertain``: a timeout, a connection error or a 5xx; the shop may or may
      not have acted on the request
    """

    def __init__(self, kind: str, status: int | None, message: str) -> None:
        super().__init__(f"{kind} ({status}): {message}")
        self.kind = kind
        self.status = status
        self.message = message


@dataclass(frozen=True)
class CreatedReturn:
    return_id: int
    return_number: str


class ShopClient:
    def __init__(
        self,
        base_url: str,
        timeout: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url, timeout=timeout, transport=transport
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        token: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        try:
            response = await self._client.request(
                method,
                path,
                json=json,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.TimeoutException as exc:
            raise ShopError(
                "uncertain", None, f"timeout: {type(exc).__name__}"
            ) from exc
        except httpx.TransportError as exc:
            raise ShopError(
                "uncertain", None, f"transport: {type(exc).__name__}"
            ) from exc
        if response.status_code >= 500:
            raise ShopError("uncertain", response.status_code, "shop server error")
        if response.status_code == 401:
            raise ShopError("unauthorized", 401, "token rejected")
        if response.status_code == 404:
            raise ShopError("not_found", 404, "not found")
        if response.status_code >= 400:
            raise ShopError("rejected", response.status_code, _error_text(response))
        return response.json()

    async def is_up(self, timeout: float) -> bool:
        """Whether the shop's own ``GET /health/`` answers 200. No token needed."""
        try:
            response = await self._client.get("/health/", timeout=timeout)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def customer_id(self, token: str) -> int:
        """The id of the token's owner. Every other profile field is dropped here."""
        data = await self._request("GET", "/api/users/profile/", token)
        return int(data["id"])

    async def list_orders(self, token: str) -> list[dict[str, Any]]:
        return safe_order_list(await self._request("GET", "/api/orders/", token))

    async def get_order(self, token: str, order_id: int) -> dict[str, Any]:
        return safe_order_detail(
            await self._request("GET", f"/api/orders/{order_id}/", token)
        )

    async def list_returns(
        self, token: str, status: str | None = None
    ) -> list[dict[str, Any]]:
        params = {"status": status} if status else None
        return safe_return_list(
            await self._request("GET", "/api/returns/", token, params=params)
        )

    async def get_return(self, token: str, return_id: int) -> dict[str, Any]:
        return safe_return_detail(
            await self._request("GET", f"/api/returns/{return_id}/", token)
        )

    async def create_return(self, token: str, body: dict[str, Any]) -> CreatedReturn:
        """POST /api/returns/. ``body`` holds the refund account: never log it."""
        data = await self._request("POST", "/api/returns/", token, json=body)
        created = data.get("return") or {}
        return CreatedReturn(int(created["id"]), str(created["return_number"]))

    async def find_open_return(self, token: str, order_id: int) -> CreatedReturn | None:
        """The order's in-progress return, if any (001 D2, D16 reconcile).

        The return list carries no order id and the order detail no order
        number (measured 2026-12-20), so each in-progress return's detail is
        read for its ``order_info.id``.
        """
        for status in IN_PROGRESS_RETURN_STATUSES:
            path: str | None = "/api/returns/"
            params: dict[str, Any] | None = {"status": status}
            while path:
                page = await self._request("GET", path, token, params=params)
                for row in _results(page):
                    detail = await self.get_return(token, int(row["id"]))
                    if detail.get("order", {}).get("id") == order_id:
                        return CreatedReturn(
                            int(detail["id"]), str(detail["return_number"])
                        )
                # DRF's "next" is an absolute URL that already holds the filter.
                path = page.get("next") if isinstance(page, dict) else None
                params = None
        return None


def _error_text(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    # The shop also answers a bare list, e.g. ["보유 포인트가 부족합니다. ..."] (measured 2026-12-20).
    if isinstance(data, list) and data:
        return str(data[0])
    if isinstance(data, dict):
        for key in ("non_field_errors", "detail", "message", "error"):
            value = data.get(key)
            if isinstance(value, list) and value:
                return str(value[0])
            if isinstance(value, str):
                return value
        for value in data.values():
            if isinstance(value, list) and value:
                return str(value[0])
    return str(data)[:200]

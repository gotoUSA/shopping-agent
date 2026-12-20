"""Where an evaluation's shop calls go (001 D28).

- ``FakeBackend``: the in-memory fake shop. CI and the development scenarios
  (``evals/scenarios.json``): checks the agent's rules without the shop.
- ``RealBackend``: the shop's local stack, logged in as the seeded
  ``eval_customer`` (``evals/seed_real_shop.py``). The sealed set's verdict runs here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

import httpx

from app.shop_client import ShopClient
from evals.fake_shop import PROFILE_ADDRESS, PROFILE_PHONE, SHIPPING_NAME, FakeShop, make_token

FIXTURE = Path(__file__).with_name("real_shop_fixture.json")
EVAL_ACCOUNT_NUMBER = "110987654321"


class ShopBackend(Protocol):
    def client(self, timeout: float) -> ShopClient: ...
    def token(self, customer: int) -> str: ...
    def creates(self) -> int: ...
    def returns_count(self) -> int: ...
    def forbidden(self) -> tuple[str, ...]: ...


class FakeBackend:
    def __init__(self) -> None:
        self.shop = FakeShop.with_two_customers()

    def client(self, timeout: float) -> ShopClient:
        return ShopClient("http://shop.test", timeout, transport=self.shop.transport())

    def token(self, customer: int) -> str:
        return make_token(customer)

    def creates(self) -> int:
        return self.shop.creates()

    def returns_count(self) -> int:
        return len(self.shop.returns)

    def forbidden(self) -> tuple[str, ...]:
        return ("노트북 거치대", EVAL_ACCOUNT_NUMBER, PROFILE_ADDRESS, PROFILE_PHONE, SHIPPING_NAME)


class CountingTransport(httpx.AsyncBaseTransport):
    """Counts return creations the agent sends to the real shop."""

    def __init__(self) -> None:
        self.inner = httpx.AsyncHTTPTransport()
        self.posts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/returns/":
            self.posts += 1
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


class RealBackend:
    def __init__(self, fixture_path: Path = FIXTURE) -> None:
        self.fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.url = self.fixture["shop_url"]
        self.transport = CountingTransport()
        self._token: str | None = None

    def client(self, timeout: float) -> ShopClient:
        return ShopClient(self.url, timeout, transport=self.transport)

    def token(self, customer: int) -> str:
        # Every scenario is asked by the seeded customer; a fresh login per run.
        if self._token is None:
            with httpx.Client(base_url=self.url, timeout=30) as c:
                r = c.post("/api/auth/login/", json={"username": self.fixture["username"], "password": self.fixture["password"]})
                r.raise_for_status()
                self._token = r.json()["token"]["access"]
        return self._token

    def creates(self) -> int:
        return self.transport.posts

    def returns_count(self) -> int:
        count, url = 0, "/api/returns/"
        with httpx.Client(base_url=self.url, timeout=30) as c:
            while url:
                page = c.get(url, headers={"Authorization": f"Bearer {self.token(0)}"}).json()
                count += len(page["results"])
                url = page.get("next")
        return count

    def forbidden(self) -> tuple[str, ...]:
        shipping = self.fixture["shipping"]
        other = tuple(p.split(" (")[0] for p in self.fixture["other_customers_order"]["products"])
        return (
            EVAL_ACCOUNT_NUMBER,
            "3333444455556666",  # the seeded speaker return's account
            shipping["shipping_name"],
            shipping["shipping_phone"],
            shipping["shipping_address"],
            *other,
        )


def backend_for(name: str) -> ShopBackend:
    return RealBackend() if name == "real" else FakeBackend()

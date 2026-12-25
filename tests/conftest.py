"""Shared fixtures. Tests marked ``requires_shop`` are skipped (and listed by
``-ra``) when the shop's local stack does not answer at AGENT_SHOP_BASE_URL.
``requires_redis`` tests are skipped when TEST_REDIS_URL is not set. The
developer's Langfuse keys are dropped, so no test sends records there (004 D8)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import httpx
import pytest

from app.settings import LANGFUSE_VARS
from app.shop_client import ShopClient
from app.store import Store
from evals.fake_shop import FakeShop

# Here and not in a fixture: the agent processes some tests start inherit it.
for _name in LANGFUSE_VARS:
    os.environ.pop(_name, None)

SHOP_URL = os.environ.get("AGENT_SHOP_BASE_URL", "http://127.0.0.1:8000")


def _shop_up() -> bool:
    try:
        return httpx.get(f"{SHOP_URL}/api/schema/", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    marked = [item for item in items if "requires_shop" in item.keywords]
    if marked and not _shop_up():
        skip = pytest.mark.skip(reason=f"shop local stack not reachable at {SHOP_URL}")
        for item in marked:
            item.add_marker(skip)
    # No default address: 6379 on a developer PC is some project's Redis. A set address
    # that does not answer is not skipped, so CI cannot lose the test without failing.
    if not os.environ.get("TEST_REDIS_URL"):
        for item in items:
            if "requires_redis" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="TEST_REDIS_URL is not set"))


@pytest.fixture
async def store(tmp_path) -> AsyncIterator[Store]:
    s = await Store.open(tmp_path / "agent.sqlite3")
    yield s
    await s.close()


@pytest.fixture
def fake_shop() -> FakeShop:
    return FakeShop.with_two_customers()


@pytest.fixture
async def shop_client(fake_shop: FakeShop) -> AsyncIterator[ShopClient]:
    client = ShopClient("http://shop.test", 0.3, transport=fake_shop.transport())
    yield client
    await client.aclose()

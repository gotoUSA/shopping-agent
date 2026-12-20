"""Running the app in-process against a fake shop and a given model."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from app.agent.llm import ChatModel
from app.main import create_app
from app.settings import Settings
from app.shop_client import ShopClient
from evals.fake_shop import FakeShop
from evals.run import parse_sse

__all__ = ["running_app", "parse_sse", "chat", "wait_until_answered", "auth"]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def running_app(
    data_dir: Path,
    llm: ChatModel,
    shop: FakeShop | None = None,
    shop_client: ShopClient | None = None,
    **settings: Any,
) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
    config = Settings(data_dir=data_dir, **settings)
    client_for_shop = shop_client or ShopClient(
        "http://shop.test", config.shop_timeout_seconds, transport=(shop or FakeShop.with_two_customers()).transport()
    )
    app = create_app(config, llm=llm, shop=client_for_shop)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://agent.test", timeout=60
        ) as client:
            yield client, app


async def chat(
    client: httpx.AsyncClient, token: str, message: str, thread_id: str | None = None
) -> tuple[httpx.Response, list[tuple[str, dict[str, Any]]]]:
    body: dict[str, Any] = {"message": message}
    if thread_id:
        body["thread_id"] = thread_id
    response = await client.post("/chat", json=body, headers=auth(token))
    events = parse_sse(response.text) if response.status_code == 200 else []
    return response, events


async def wait_until_answered(
    client: httpx.AsyncClient, token: str, thread_id: str, timeout: float = 10.0
) -> dict[str, Any]:
    """Poll the messages endpoint until no request is waiting on Gemini."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        data = (await client.get(f"/threads/{thread_id}/messages", headers=auth(token))).json()
        if not data["waiting"] or loop.time() > deadline:
            return data
        await asyncio.sleep(0.05)

"""Running the app in-process against a fake shop and a given model."""

from __future__ import annotations

import asyncio
import importlib.util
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

__all__ = [
    "running_app", "parse_sse", "chat", "wait_until_answered", "auth", "demo_web", "demo_web_health",
]  # fmt: skip

_spec = importlib.util.spec_from_file_location(
    "demo_web_script", Path(__file__).resolve().parents[1] / "scripts" / "demo_web.py"
)
demo_web = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(demo_web)


async def demo_web_health(
    monkeypatch, version: str, agent_answer: httpx.Response | Exception
) -> tuple[httpx.Response, list[httpx.Request]]:
    """The demo page's own GET /healthz over a scripted agent, and what it sent there."""
    sent: list[httpx.Request] = []

    def agent(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if isinstance(agent_answer, Exception):
            raise agent_answer
        return agent_answer

    def no_login() -> str:
        raise AssertionError("/healthz logged in to the shop")

    monkeypatch.setattr(demo_web, "VERSION", version)
    monkeypatch.setattr(demo_web.demo, "shop_login", no_login)
    monkeypatch.setattr(demo_web, "_token", None)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(agent), base_url="http://agent.test"
    ) as agent_client:
        monkeypatch.setattr(demo_web.app.state, "agent", agent_client, raising=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=demo_web.app), base_url="http://web.test"
        ) as client:
            return await client.get("/healthz"), sent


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

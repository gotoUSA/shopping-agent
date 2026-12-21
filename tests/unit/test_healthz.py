"""GET /healthz of the agent and of the demo page (002 D9): what a deploy is judged by."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from app.settings import HEALTH_SHOP_TIMEOUT_SECONDS
from app.shop_client import ShopClient
from evals.fake_llm import ScriptedLLM
from tests.helpers import demo_web, demo_web_health, running_app

UPDATE_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "update.sh"


def shop_answering(answer: int | Exception) -> tuple[ShopClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json={"status": "ok"})

    return ShopClient("http://shop.test", 10.0, transport=httpx.MockTransport(handle)), seen


@pytest.mark.parametrize(
    ("answer", "up"),
    [
        (200, True),
        (503, False),
        (301, False),  # the shop's production settings redirect HTTP unless told not to (002 G6)
        (httpx.ConnectError("refused"), False),
        (httpx.ReadTimeout("slow"), False),
    ],
)
async def test_is_up_only_a_200_from_the_shops_health_path_counts(answer, up):
    client, seen = shop_answering(answer)
    assert await client.is_up(1.5) is up
    await client.aclose()
    [request] = seen
    assert (request.method, request.url.path) == ("GET", "/health/")
    assert "authorization" not in request.headers
    # its own short wait, not the 10 s of the other shop calls
    assert request.extensions["timeout"]["read"] == 1.5


@pytest.mark.parametrize(
    ("answer", "status", "state"),
    [(200, 200, "ok"), (httpx.ConnectError("refused"), 503, "unavailable")],
)
async def test_agent_healthz_follows_the_shop_without_a_token_or_a_model_call(
    tmp_path, answer, status, state
):
    llm = ScriptedLLM()
    client_for_shop, seen = shop_answering(answer)
    async with running_app(tmp_path, llm, shop_client=client_for_shop, version="abc123") as (client, _):
        response = await client.get("/healthz")
    assert response.status_code == status
    assert response.json() == {"status": state, "version": "abc123", "shop": state}
    assert llm.requests == []
    assert [r.extensions["timeout"]["read"] for r in seen] == [HEALTH_SHOP_TIMEOUT_SECONDS]


AGENT_OK = {"status": "ok", "version": "v2", "shop": "ok"}
AGENT_WITHOUT_SHOP = {"status": "unavailable", "version": "v2", "shop": "unavailable"}


@pytest.mark.parametrize(
    ("agent_answer", "status", "expected"),
    [
        (
            httpx.Response(200, json=AGENT_OK),
            200,
            {"status": "ok", "agent": "ok", "agent_version": "v2", "shop": "ok"},
        ),
        (
            httpx.Response(503, json=AGENT_WITHOUT_SHOP),
            503,
            {"status": "unavailable", "agent": "ok", "agent_version": "v2", "shop": "unavailable"},
        ),
        (
            # drill E1: a handler that raises answers plain text
            httpx.Response(500, text="Internal Server Error"),
            503,
            {"status": "unavailable", "agent": "unavailable", "agent_version": None, "shop": "unknown"},
        ),
        (
            httpx.ConnectError("refused"),
            503,
            {"status": "unavailable", "agent": "unavailable", "agent_version": None, "shop": "unknown"},
        ),
    ],
)
async def test_page_healthz_reports_both_versions_and_who_is_down(
    monkeypatch, agent_answer, status, expected
):
    response, sent = await demo_web_health(monkeypatch, "v1", agent_answer)
    assert response.status_code == status
    assert response.json() == {"version": "v1", **expected}
    [request] = sent
    assert request.url.path == "/healthz"
    assert request.extensions["timeout"]["read"] == demo_web.HEALTH_AGENT_TIMEOUT_SECONDS


def test_health_waits_get_longer_outwards_so_the_slow_part_is_named():
    curl = float(re.search(r"^CURL_TIMEOUT_SECONDS=(\d+)", UPDATE_SCRIPT.read_text("utf-8"), re.M)[1])
    assert HEALTH_SHOP_TIMEOUT_SECONDS < demo_web.HEALTH_AGENT_TIMEOUT_SECONDS < curl

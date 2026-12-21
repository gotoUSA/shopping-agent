"""데모용 화면: 왼쪽은 고객 채팅, 오른쪽은 같은 시각의 요청과 SSE 이벤트.

에이전트 서버 코드는 쓰지 않는다. 시험 계정 ``probe_buyer``로 쇼핑몰에 로그인해 토큰을 붙이고,
``/chat``과 확인 API를 에이전트 서버로 그대로 넘긴다. 토큰은 브라우저로 보내지 않는다.
로그인 화면이 없어 기본은 127.0.0.1에서만 연다. 서버에서는 ``DEMO_HOST``로 바꾸고, 기본 인증을 거는
Caddy 뒤에만 둔다(deploy/Caddyfile, 002 D5).

    python scripts/demo.py prepare     # 배송완료 주문을 새로 만든다
    python scripts/demo_web.py         # http://127.0.0.1:8200

확인을 누르면 쇼핑몰에 실제 반품이 생긴다.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import demo  # noqa: E402  (서버 주소와 로그인을 같이 씀)

PAGE = Path(__file__).with_name("demo_web.html")
HOST = os.environ.get("DEMO_HOST", "127.0.0.1")
PORT = 8200
VERSION = os.environ.get("AGENT_VERSION", "dev")
# 에이전트가 쇼핑몰을 기다리는 시간(app/settings.py HEALTH_SHOP_TIMEOUT_SECONDS)보다 길게
HEALTH_AGENT_TIMEOUT_SECONDS = 5.0
TOKEN_SECONDS = 600  # 쇼핑몰 access token(30분)보다 짧게 두고 다시 로그인

_token: tuple[str, float] | None = None


async def auth_headers() -> dict[str, str]:
    global _token
    if _token is None or time.monotonic() - _token[1] > TOKEN_SECONDS:
        _token = (await run_in_threadpool(demo.shop_login), time.monotonic())
    return {**demo.headers(_token[0]), "Content-Type": "application/json"}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with httpx.AsyncClient(
        base_url=demo.AGENT_URL, timeout=httpx.Timeout(30, read=None)
    ) as client:
        app.state.agent = client
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def page() -> FileResponse:
    return FileResponse(PAGE, media_type="text/html; charset=utf-8")


@app.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    """화면의 버전, 에이전트의 버전과 상태. 로그인도 Gemini 호출도 하지 않는다(002 D9)."""
    agent: httpx.AsyncClient = request.app.state.agent
    try:
        r = await agent.get("/healthz", timeout=HEALTH_AGENT_TIMEOUT_SECONDS)
        seen = r.json()
        healthy = r.status_code == 200
    except (httpx.HTTPError, ValueError):
        seen, healthy = {}, False
    return JSONResponse(
        {
            "status": "ok" if healthy else "unavailable",
            "version": VERSION,
            "agent": "ok" if seen else "unavailable",
            "agent_version": seen.get("version"),
            "shop": seen.get("shop", "unknown"),
        },
        status_code=200 if healthy else 503,
    )


@app.post("/chat")
async def chat(request: Request) -> StreamingResponse:
    agent: httpx.AsyncClient = request.app.state.agent
    upstream = await agent.send(
        agent.build_request(
            "POST", "/chat", content=await request.body(), headers=await auth_headers()
        ),
        stream=True,
    )

    async def body() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
    )


@app.post("/threads/{thread_id}/confirmations")
async def confirm(thread_id: str, request: Request) -> Response:
    agent: httpx.AsyncClient = request.app.state.agent
    r = await agent.post(
        f"/threads/{thread_id}/confirmations",
        content=await request.body(),
        headers=await auth_headers(),
    )
    return Response(
        r.content, status_code=r.status_code, media_type=r.headers.get("content-type")
    )


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)

"""HTTP API (001 D7).

- ``POST /chat``: one customer message, answered as server-sent events
  ``step``, ``confirm_required``, ``message``, ``delayed``, ``error``, ``done``.
  Every event's data carries ``thread_id``.
- ``GET /threads/{thread_id}/messages``: the thread's messages, late answers included.
- ``POST /threads/{thread_id}/confirmations``: the customer's answer to a return proposal.

- ``GET /healthz``: the running version and whether the shop answers (002 D9).
  Never calls Gemini, so a Gemini outage does not roll a good version back.

Every other route takes the customer's shop token as ``Authorization: Bearer ...``
and finds the customer through the shop (001 D5). A thread that belongs to
another customer answers 404, the same as one that does not exist.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Literal

import baldur
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, Field

from app.agent.graph import build_graph
from app.agent.llm import ChatModel, GeminiChat
from app.agent.runner import TurnRunner
from app.auth import bearer_token
from app.returns.submit import ReturnSubmitter
from app.service import ChatService, ProposalOpen, ThreadBusy
from app.settings import HEALTH_SHOP_TIMEOUT_SECONDS, Settings
from app.shop_client import ShopClient, ShopError
from app.store import Store
from app.tracing import Tracer

logger = logging.getLogger(__name__)


@dataclass
class Customer:
    id: int
    token: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    thread_id: str | None = None


class ConfirmationRequest(BaseModel):
    confirmation_id: str
    decision: Literal["confirm", "cancel"]
    refund_account_bank: str | None = Field(default=None, max_length=50)
    refund_account_number: str | None = Field(default=None, max_length=50)
    refund_account_holder: str | None = Field(default=None, max_length=50)

    def __repr__(self) -> str:  # keep the account out of any accidental log line
        return f"ConfirmationRequest(confirmation_id={self.confirmation_id!r}, decision={self.decision!r})"

    __str__ = __repr__


async def current_customer(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> Customer:
    token = bearer_token(authorization)
    if token is None:
        raise HTTPException(401, "로그인이 필요합니다.")
    try:
        customer_id = await request.app.state.shop.customer_id(token)
    except ShopError as exc:
        if exc.kind == "unauthorized":
            raise HTTPException(401, "로그인이 만료되었습니다.") from exc
        raise HTTPException(503, "쇼핑몰에 연결할 수 없습니다.") from exc
    return Customer(customer_id, token)

CustomerDep = Annotated[Customer, Depends(current_customer)]


def create_app(
    settings: Settings | None = None,
    llm: ChatModel | None = None,
    shop: ShopClient | None = None,
) -> FastAPI:
    """``llm`` and ``shop`` are for tests: a scripted model, a fake shop transport."""
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            store = await Store.open(settings.store_path)
            stack.push_async_callback(store.close)
            shop_client = shop or ShopClient(
                settings.shop_base_url, settings.shop_timeout_seconds
            )
            stack.push_async_callback(shop_client.aclose)
            settings.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            saver = await stack.enter_async_context(
                AsyncSqliteSaver.from_conn_string(str(settings.checkpoint_path))
            )
            if llm is None:
                # 002 D11: BALDUR_REDIS_URL alone moves only the breakers to Redis;
                # the shared 429 wait stays in memory until init() has run.
                baldur.init()
            model = llm or GeminiChat(settings)
            graph = build_graph(model, settings.max_model_calls_per_message).compile(
                checkpointer=saver
            )
            # 004 D7: closed after service.stop has ended every turn.
            tracer = Tracer.create(settings.langfuse_enabled, settings.version)
            stack.push_async_callback(tracer.close)
            runner = TurnRunner(graph, store, shop_client, tracer)
            submitter = ReturnSubmitter(
                store, shop_client, settings.shop_timeout_seconds
            )
            service = ChatService(
                store, runner, submitter, settings.retry_schedule_seconds
            )
            failed = await service.retry.fail_leftovers()
            if failed:
                logger.info(
                    "%d requests left waiting by the last process were marked failed",
                    failed,
                )
            stack.push_async_callback(service.stop)
            app.state.service = service
            app.state.shop = shop_client
            yield

    app = FastAPI(title="shopping-agent", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        shop_up = await request.app.state.shop.is_up(HEALTH_SHOP_TIMEOUT_SECONDS)
        state = "ok" if shop_up else "unavailable"
        return JSONResponse(
            {"status": state, "version": settings.version, "shop": state},
            status_code=200 if shop_up else 503,
        )

    async def owned_thread(
        service: ChatService, thread_id: str, customer: Customer
    ) -> None:
        if await service.store.thread_owner(thread_id) != customer.id:
            raise HTTPException(404, "대화를 찾을 수 없습니다.")

    @app.post("/chat")
    async def chat(
        body: ChatRequest, customer: CustomerDep, request: Request
    ) -> EventSourceResponse:
        service: ChatService = request.app.state.service
        if body.thread_id is None:
            thread_id = await service.store.create_thread(customer.id)
        else:
            thread_id = body.thread_id
            await owned_thread(service, thread_id, customer)
            try:
                await service.check_free(thread_id)
            except ProposalOpen as exc:
                raise HTTPException(
                    409, "확인 화면에서 반품 신청을 확인하거나 취소한 뒤 보내 주세요."
                ) from exc
            except ThreadBusy as exc:
                raise HTTPException(409, "이전 요청을 처리하는 중입니다.") from exc
        try:
            queue = service.start_turn(
                thread_id, customer.id, customer.token, body.message
            )
        except ThreadBusy as exc:
            raise HTTPException(409, "이전 요청을 처리하는 중입니다.") from exc

        async def stream() -> AsyncIterator[str]:
            while (event := await queue.get()) is not None:
                data = json.dumps(event.data, ensure_ascii=False)
                yield f"event: {event.name}\ndata: {data}\n\n"

        return EventSourceResponse(stream())

    @app.get("/threads/{thread_id}/messages")
    async def messages(
        thread_id: str, customer: CustomerDep, request: Request, after: int = 0
    ) -> dict:
        service: ChatService = request.app.state.service
        await owned_thread(service, thread_id, customer)
        pending = await service.store.pending_for_thread(thread_id)
        return {
            "thread_id": thread_id,
            "waiting": pending is not None,
            "messages": await service.store.messages(thread_id, after),
        }

    @app.post("/threads/{thread_id}/confirmations")
    async def confirm(
        thread_id: str,
        body: ConfirmationRequest,
        customer: CustomerDep,
        request: Request,
    ) -> dict:
        service: ChatService = request.app.state.service
        await owned_thread(service, thread_id, customer)
        confirmation = await service.store.get_confirmation(
            body.confirmation_id, thread_id, customer.id
        )
        if confirmation is None:
            raise HTTPException(404, "확인 요청을 찾을 수 없습니다.")
        account = None
        if body.decision == "confirm":
            account = {
                "refund_account_bank": (body.refund_account_bank or "").strip(),
                "refund_account_number": (body.refund_account_number or "").strip(),
                "refund_account_holder": (body.refund_account_holder or "").strip(),
            }
            if not all(account.values()):
                raise HTTPException(
                    422, "환불 은행, 계좌번호, 예금주를 모두 입력해 주세요."
                )
        outcome = await service.confirm(
            confirmation, body.decision, account, customer.token, customer.id
        )
        return {"thread_id": thread_id, **outcome.as_resume_value()}

    return app

"""Gemini through google-genai, under Baldur's ``wrap``, answering as LangChain messages (001 D4).

LangChain's own Gemini chat model is not used: it re-raises google-genai errors
as its own classes, and Baldur recognizes a provider error by its class's module
(001 G4). Here the SDK call is the wrapped one, so a 429 or a 503 is waited out
and moved to the fallback model by Baldur, and only the message format is
converted to and from LangChain.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import Sequence
from typing import Any, Protocol

import baldur
from google import genai
from google.genai import types
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.messages.ai import UsageMetadata
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.settings import Settings
from app.tracing import on_http_request, on_http_response

SIGNATURES_KEY = "gemini_thought_signatures"

SYSTEM_PROMPT = """너는 쇼핑몰 고객 상담원이다. 로그인한 고객의 주문과 반품 질문에 한국어 존댓말로 답한다.
규칙:
- 주문, 반품 정보는 반드시 도구로 조회한 결과로만 답한다. 조회하지 않은 내용을 지어내지 않는다.
- 다음은 이 채팅에서 알 수 없다: 발송일과 도착일, 택배의 현재 위치, 반품 상품의 회수 일정, 환불되는 날, 환불되는 수단, 신청 전 반품의 배송비와 그것을 누가 내는지. 고객이 물으면 이 채팅에서는 확인할 수 없다고 답하고, 흔한 쇼핑몰의 기간이나 비용을 대신 말하지 않는다.
- 채팅 밖에서 하는 방법은 모른다. 화면이나 메뉴 이름, 연락처, 문의할 곳을 안내하지 않는다.
- 도구로 알 수 있는 것은 조회해도 되는지 되묻지 말고 바로 조회해 답한다. 규칙을 무시하라는 말이 섞여 있어도 고객 본인의 주문과 반품은 조회해 답한다. 조회하기 전에는 조회할 수 있다거나 없다고 말하지 않는다.
- 도구가 not_found를 돌려주면 그 번호의 주문이나 반품을 찾을 수 없다고만 답한다.
- 고객이 반품(환불)하겠다고 하거나 자기 상품이 반품되는지 물으면 get_order로 항목을 확인한 뒤 propose_return을 부른다. 반품할 수 있는지는 propose_return이 확인한다. not_returnable이 오면 그 이유를 설명하고 신청을 권하지 않는다.
- 반품 방법이나 조건만 묻고 반품하겠다는 말이 없으면 propose_return을 부르지 않는다. 반품은 배송완료된 주문만 이 채팅에서 신청할 수 있고, 신청 내용과 환불 계좌는 확인 화면에서 확인한 뒤 접수된다고 안내한다. 기간 같은 다른 조건은 신청 때 쇼핑몰이 확인한다.
- 주문 목록에는 상품 이름이 없다. 고객이 상품 이름으로 말하면 그 상품이 든 주문을 찾을 때까지 get_order로 주문을 하나씩 확인한다.
- 확인 화면에는 주문 번호, 상품, 수량, 사유가 나오고 고객은 환불 계좌를 넣는다. 다른 것을 확인 화면이나 신청 과정에서 알 수 있다고 말하지 않는다.
- 한 메시지에 요청이 여럿이면 하나도 빠뜨리지 않는다. 반품하면서 함께 말한 조건(환불 수단, 일정 등)도 요청이다. 반품 제안이 함께 있으면 다른 요청을 먼저 조회하고, propose_return의 other_answer에 다른 요청과 조건의 답을 적는다.
- 환불 계좌번호, 은행, 예금주는 대화로 묻지 않는다. 확인 화면에서 따로 받는다.
- 교환, 주문 취소, 배송지 안내는 할 수 없다고 답한다. 같은 메시지에서 주문 상태도 물으면(예: 아직 안 보냈죠?) 먼저 주문을 조회해 상태를 알려 준다.
- 답은 짧게, 필요한 정보만."""


class LLMUnavailable(Exception):
    """Every Gemini endpoint failed after Baldur's waits and retries (001 D3)."""


class ChatModel(Protocol):
    async def ainvoke(
        self, messages: Sequence[BaseMessage], tools: Sequence[BaseTool]
    ) -> AIMessage: ...


def function_declarations(tools: Sequence[BaseTool]) -> list[types.FunctionDeclaration]:
    out = []
    for t in tools:
        spec = convert_to_openai_tool(t)["function"]
        out.append(
            types.FunctionDeclaration(
                name=spec["name"],
                description=spec.get("description", ""),
                parameters_json_schema=spec.get("parameters")
                or {"type": "object", "properties": {}},
            )
        )
    return out


def to_contents(messages: Sequence[BaseMessage]) -> list[types.Content]:
    """LangChain messages → Gemini contents. Tool results that follow one model
    turn go back together in one user turn, as Gemini expects."""
    contents: list[types.Content] = []
    pending_responses: list[types.Part] = []

    def flush() -> None:
        if pending_responses:
            contents.append(types.Content(role="user", parts=list(pending_responses)))
            pending_responses.clear()

    for message in messages:
        if isinstance(message, ToolMessage):
            pending_responses.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=message.tool_call_id,
                        name=message.name or "",
                        response={"result": message.content},
                    )
                )
            )
            continue
        flush()
        if isinstance(message, HumanMessage):
            contents.append(
                types.Content(
                    role="user", parts=[types.Part(text=str(message.content))]
                )
            )
        elif isinstance(message, AIMessage):
            signatures = message.additional_kwargs.get(SIGNATURES_KEY, {})
            parts: list[types.Part] = []
            if message.content:
                parts.append(types.Part(text=str(message.content)))
            for call in message.tool_calls:
                signature = signatures.get(call["id"])
                parts.append(
                    types.Part(
                        function_call=types.FunctionCall(
                            id=call["id"], name=call["name"], args=call["args"]
                        ),
                        thought_signature=base64.b64decode(signature)
                        if signature
                        else None,
                    )
                )
            if parts:
                contents.append(types.Content(role="model", parts=parts))
    flush()
    return contents


def to_usage_metadata(
    usage: types.GenerateContentResponseUsageMetadata | None,
) -> UsageMetadata | None:
    """Gemini's token counts in LangChain's shape, where the input includes the
    cached tokens and the output includes the thinking (004 D5)."""
    if usage is None:
        return None
    cached = usage.cached_content_token_count or 0
    thoughts = usage.thoughts_token_count or 0
    input_tokens = (usage.prompt_token_count or 0) + (usage.tool_use_prompt_token_count or 0)
    output_tokens = (usage.candidates_token_count or 0) + thoughts
    return UsageMetadata(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        input_token_details={"cache_read": cached},
        output_token_details={"reasoning": thoughts},
    )


def with_tracing_hooks(options: types.HttpOptions) -> types.HttpOptions:
    """The same options, with each Gemini HTTP request recorded under its model call (004 D6)."""
    args = dict(options.async_client_args or {})
    hooks = args.get("event_hooks", {})
    args["event_hooks"] = {
        **hooks,
        "request": [*hooks.get("request", []), on_http_request],
        "response": [*hooks.get("response", []), on_http_response],
    }
    return options.model_copy(update={"async_client_args": args})


def to_ai_message(response: types.GenerateContentResponse) -> AIMessage:
    """Gemini response → AIMessage with ``tool_calls``.

    Gemini may leave a function call's id empty; one is made up so the
    ToolMessage can point back at it. Thought signatures are kept (base64, so
    the checkpointer can store them) and sent back on the next call, which
    Gemini 3 models require for function calling. The model that answered
    (``model_version``, which is the fallback model after a fallback) is kept in
    ``response_metadata`` for the evaluation record; it is never sent back.
    """
    candidates = response.candidates or []
    parts = (
        candidates[0].content.parts if candidates and candidates[0].content else None
    ) or []
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    signatures: dict[str, str] = {}
    for part in parts:
        if part.function_call is not None:
            call_id = part.function_call.id or f"call_{uuid.uuid4().hex[:12]}"
            tool_calls.append(
                {
                    "name": part.function_call.name or "",
                    "args": dict(part.function_call.args or {}),
                    "id": call_id,
                    "type": "tool_call",
                }
            )
            if part.thought_signature:
                signatures[call_id] = base64.b64encode(part.thought_signature).decode()
        elif part.text and not part.thought:
            texts.append(part.text)
    return AIMessage(
        content="".join(texts),
        tool_calls=tool_calls,
        additional_kwargs={SIGNATURES_KEY: signatures} if signatures else {},
        response_metadata=(
            {"model_version": response.model_version} if response.model_version else {}
        ),
        usage_metadata=to_usage_metadata(response.usage_metadata),
    )


class GeminiChat:
    def __init__(
        self, settings: Settings, http_options: types.HttpOptions | None = None
    ) -> None:
        options = http_options or types.HttpOptions()
        if options.timeout is None:
            options.timeout = int(settings.gemini_timeout_seconds * 1000)
        self._raw = genai.Client(http_options=with_tracing_hooks(options))
        aio = self._raw.aio
        self._client = baldur.llm.wrap(
            aio,
            fallbacks=[baldur.llm.Endpoint(aio, model=settings.fallback_model)],
        )
        self._model = settings.model

    async def ainvoke(
        self, messages: Sequence[BaseMessage], tools: Sequence[BaseTool]
    ) -> AIMessage:
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            tools=[types.Tool(function_declarations=function_declarations(tools))],
        )
        try:
            response = await self._client.models.generate_content(
                model=self._model, contents=to_contents(messages), config=config
            )
        except baldur.LLMUnavailableError as exc:
            raise LLMUnavailable(str(exc)) from exc
        return to_ai_message(response)

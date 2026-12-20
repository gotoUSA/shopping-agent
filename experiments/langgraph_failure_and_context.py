"""001 구현 순서 3 보충: 고객 토큰을 어디에 두면 체크포인터에 안 남는가, 실패한 노드를 다시 돌릴 수 있는가.

확인하는 것:
1. config["configurable"]에 넣은 값이 SQLite 파일에 남는가
2. ainvoke(context=...)(Runtime context)에 넣은 값이 남는가
3. contextvars에 넣은 값이 노드 안에서 보이는가(파일에는 당연히 없음)
4. 노드가 예외로 끝난 뒤 ainvoke(None, cfg)로 그 노드부터 다시 돌릴 수 있는가(D3 재시도)
5. ToolNode 안 도구에서 interrupt를 부르면 멈추고, 재개 때 도구가 다시 실행되는가

실행: python experiments/langgraph_failure_and_context.py <작업 폴더>
"""

from __future__ import annotations

import asyncio
import contextvars
import sys
from dataclasses import dataclass
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import START, END, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

CFG_MARK = "CFG-TOKEN-1111"
CTX_MARK = "CTX-TOKEN-2222"
VAR_MARK = "VAR-TOKEN-3333"
token_var: contextvars.ContextVar[str] = contextvars.ContextVar("token")
seen: dict = {}
fail = {"on": True}
tool_runs: list[str] = []


@dataclass
class Ctx:
    token: str


@tool
def propose(order_id: int) -> str:
    """Propose a return."""
    tool_runs.append("propose-start")
    seen["var_in_tool"] = token_var.get(None)
    answer = interrupt({"order_id": order_id})
    tool_runs.append("propose-after")
    return f"outcome={answer}"


async def agent(state: MessagesState, runtime: Runtime[Ctx]) -> dict:
    seen["ctx_in_node"] = runtime.context.token if runtime.context else None
    seen["var_in_node"] = token_var.get(None)
    if fail["on"]:
        raise RuntimeError("llm down")
    if any(m.type == "tool" for m in state["messages"]):
        return {"messages": [AIMessage(content="done")]}
    return {
        "messages": [
            AIMessage(content="", tool_calls=[{"name": "propose", "args": {"order_id": 7}, "id": "call-1"}])
        ]
    }


def route(state: MessagesState) -> str:
    last = state["messages"][-1]
    return "tools" if getattr(last, "tool_calls", None) else END


def build():
    g = StateGraph(MessagesState, context_schema=Ctx)
    g.add_node("agent", agent)
    g.add_node("tools", ToolNode([propose]))
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route)
    g.add_edge("tools", "agent")
    return g


def file_bytes(db: Path) -> bytes:
    raw = b""
    for p in [db, Path(str(db) + "-wal")]:
        if p.exists():
            raw += p.read_bytes()
    return raw


async def main() -> None:
    work = Path(sys.argv[1])
    work.mkdir(parents=True, exist_ok=True)
    db = work / "cp_ctx.sqlite"
    for p in work.glob(db.name + "*"):
        p.unlink()
    cfg = {"configurable": {"thread_id": "t1", "token": CFG_MARK}}
    token_var.set(VAR_MARK)
    result: dict = {}
    async with AsyncSqliteSaver.from_conn_string(str(db)) as saver:
        graph = build().compile(checkpointer=saver)
        try:
            await graph.ainvoke({"messages": [HumanMessage("hi")]}, cfg, context=Ctx(CTX_MARK))
            result["first_run_raised"] = False
        except RuntimeError:
            result["first_run_raised"] = True
        st = await graph.aget_state(cfg)
        result["after_failure_next"] = list(st.next)
        result["after_failure_messages"] = [m.type for m in st.values["messages"]]
    async with AsyncSqliteSaver.from_conn_string(str(db)) as saver:
        graph = build().compile(checkpointer=saver)
        fail["on"] = False
        out = await graph.ainvoke(None, cfg, context=Ctx(CTX_MARK))
        result["retry_interrupted"] = "__interrupt__" in out
        out2 = await graph.ainvoke(Command(resume="ok"), cfg, context=Ctx(CTX_MARK))
        result["final_messages"] = [(m.type, m.content) for m in out2["messages"]]
    raw = file_bytes(db)
    result.update(
        {
            "tool_runs": tool_runs,
            "seen": seen,
            "configurable_in_file": CFG_MARK.encode() in raw,
            "context_in_file": CTX_MARK.encode() in raw,
            "contextvar_in_file": VAR_MARK.encode() in raw,
        }
    )
    for k, v in result.items():
        print(k, "=", v)


if __name__ == "__main__":
    asyncio.run(main())

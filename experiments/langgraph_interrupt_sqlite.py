"""001 구현 순서 3: LangGraph interrupt 재개와 AsyncSqliteSaver 재시작 동작을 문서와 대조.

확인하는 것:
1. interrupt에서 멈춘 그래프를 체크포인터를 닫았다 다시 연 뒤(서버 재시작 흉내) 재개할 수 있는가
2. 재개하면 노드가 처음부터 다시 실행되는가(문서: "re-executing all logic")
3. 재개 값(Command(resume=...))이 체크포인터 SQLite 파일에 남는가(D1이 피한 경로)
4. 재개 값을 상태에 넣지 않으면 파일에서 사라지는가

실행: python experiments/langgraph_interrupt_sqlite.py <작업 폴더>
"""

from __future__ import annotations

import asyncio
import operator
import sys
from pathlib import Path
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command, interrupt

MARK_RESUME = "RESUME-MARKER-9f3a"
calls: list[str] = []


class State(TypedDict):
    log: Annotated[list[str], operator.add]


def build(keep_resume_in_state: bool):
    def ask(state: State) -> dict:
        calls.append("ask-start")
        answer = interrupt({"question": "confirm?"})
        calls.append("ask-after")
        return {"log": [answer if keep_resume_in_state else "answered"]}

    g = StateGraph(State)
    g.add_node("ask", ask)
    g.add_edge(START, "ask")
    return g


async def run(db: Path, keep: bool) -> dict:
    calls.clear()
    cfg = {"configurable": {"thread_id": f"t-{keep}"}}
    async with AsyncSqliteSaver.from_conn_string(str(db)) as saver:
        graph = build(keep).compile(checkpointer=saver)
        out1 = await graph.ainvoke({"log": ["start"]}, cfg)
    interrupted = "__interrupt__" in out1
    # 체크포인터를 닫고 새로 연다 = 서버 재시작
    async with AsyncSqliteSaver.from_conn_string(str(db)) as saver:
        graph = build(keep).compile(checkpointer=saver)
        state_before = await graph.aget_state(cfg)
        out2 = await graph.ainvoke(Command(resume=MARK_RESUME), cfg)
    raw = db.read_bytes()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            raw += p.read_bytes()
    return {
        "keep_resume_in_state": keep,
        "interrupted_first_run": interrupted,
        "pending_interrupt_after_restart": bool(state_before.interrupts),
        "final_log": out2["log"],
        "node_calls": list(calls),
        "resume_value_in_sqlite_bytes": MARK_RESUME.encode() in raw,
    }


async def main() -> None:
    work = Path(sys.argv[1])
    work.mkdir(parents=True, exist_ok=True)
    for keep in (True, False):
        db = work / f"cp_{keep}.sqlite"
        for p in work.glob(db.name + "*"):
            p.unlink()
        print(await run(db, keep))


if __name__ == "__main__":
    asyncio.run(main())

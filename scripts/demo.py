"""데모 녹화용 클라이언트: 에이전트 서버에 /chat과 확인 API를 보내고 SSE 이벤트를 읽기 좋게 출력한다.

에이전트 서버 코드는 쓰지 않고 HTTP로만 부른다. 고객은 쇼핑몰 로컬 스택의 시험 계정
``probe_buyer``(probes/shop_duplicate_return.py, 12-19 api-probe가 만든 계정)다.
봉인 세트의 시험 고객 ``eval_customer``는 쓰지 않는다.

    python scripts/demo.py prepare            # 배송완료 주문 하나를 새로 만든다(Gemini 안 씀)
    python scripts/demo.py run --order 372    # 장면 1~3을 차례로(Enter로 넘김)
    python scripts/demo.py chat "메시지" [--thread ID]   # 메시지 하나만(다시 찍을 때)

``prepare``는 쇼핑몰에 실제 주문을 만들고 로컬 DB에서 배송완료로 바꾼다.
``run``에서 확인을 누르면 쇼핑몰에 실제 반품이 생긴다.
계좌번호는 확인 API 요청에만 실리고, 화면에는 끝 네 자리만 보인다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "probes"))

import shop_duplicate_return as probe  # noqa: E402  (계정과 주문 만드는 법을 그대로 씀)

AGENT_URL = os.environ.get("DEMO_AGENT_URL", "http://127.0.0.1:8100")
SHOP_URL = os.environ.get("AGENT_SHOP_BASE_URL", probe.BASE)
OTHER_CUSTOMERS_ORDER = 201  # 로컬 DB에서 다른 계정의 주문(probe_buyer에게는 404)
DEMO_ACCOUNT = {
    "refund_account_bank": "부산은행",
    "refund_account_number": "1234567890",  # 지어낸 번호(probes와 같은 값)
    "refund_account_holder": "프로브",
}
FIELD_LABELS = {
    "refund_account_bank": "환불 은행",
    "refund_account_number": "계좌번호",
    "refund_account_holder": "예금주",
}


def parse_sse(lines: Iterable[str]) -> Iterator[tuple[str, dict[str, Any]]]:
    """``event:``와 ``data:`` 줄을 (이벤트 이름, data) 쌍으로 묶는다. 빈 줄이 한 이벤트의 끝."""
    name, data = "message", []
    for line in lines:
        if line == "":
            if data:
                yield name, json.loads("\n".join(data))
            name, data = "message", []
        elif line.startswith("event:"):
            name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data.append(line[len("data:") :].strip())
    if data:
        yield name, json.loads("\n".join(data))


def mask(value: str) -> str:
    """화면용: 끝 네 자리만 남긴다."""
    return "*" * max(len(value) - 4, 0) + value[-4:]


def say(text: str = "") -> None:
    print(text, flush=True)


def pause(enabled: bool, what: str) -> None:
    if enabled:
        input(f"\n(Enter: {what}) ")


def shop_login() -> str:
    with httpx.Client(base_url=SHOP_URL, timeout=30) as client:
        return probe.login(client)


def headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def chat(
    token: str, text: str, thread_id: str | None
) -> tuple[str | None, dict[str, Any] | None]:
    """메시지 하나를 보내고 이벤트를 출력한다. (thread_id, 확인 화면 data 또는 None)을 돌려준다."""
    say(f"\n[고객] {text}")
    say(f"  POST /chat  thread_id={thread_id or '(새 대화)'}")
    body: dict[str, Any] = {"message": text}
    if thread_id:
        body["thread_id"] = thread_id
    confirm: dict[str, Any] | None = None
    with httpx.Client(
        base_url=AGENT_URL, timeout=httpx.Timeout(30, read=None)
    ) as client:
        with client.stream("POST", "/chat", json=body, headers=headers(token)) as r:
            if r.status_code != 200:
                r.read()
                say(f"  {r.status_code} {r.text}")
                return thread_id, None
            for name, data in parse_sse(r.iter_lines()):
                thread_id = data.get("thread_id", thread_id)
                if name == "step":
                    say(f"  [step] {data['label']} ({data['tool']})")
                elif name == "message":
                    say(f"[상담] {data['text']}")
                elif name == "confirm_required":
                    confirm = data
                    show_confirmation(data)
                elif name in ("delayed", "error"):
                    say(f"  [{name}] {data.get('text', '')}")
                elif name == "done":
                    say("  [done]")
    return thread_id, confirm


def show_confirmation(data: dict[str, Any]) -> None:
    proposal = data["proposal"]
    say("  [confirm_required] 확인 화면")
    say(f"    주문 {proposal['order_id']}")
    for item in proposal["items"]:
        say(
            f"    {item['product_name']} {item['quantity']}개 (항목 {item['order_item_id']})"
        )
    say(
        f"    사유: {proposal['reason_display']} {proposal.get('reason_detail') or ''}".rstrip()
    )
    fields = ", ".join(FIELD_LABELS.get(f, f) for f in data["required_fields"])
    say(f"    입력칸: {fields}")
    say(f"    confirmation_id={data['confirmation_id']}")


def ask_account(interactive: bool) -> dict[str, str]:
    account = dict(DEMO_ACCOUNT)
    if interactive:
        say("\n  환불 계좌(Enter = 데모 값)")
        for key, label in FIELD_LABELS.items():
            typed = input(
                f"    {label} [{mask(account[key]) if key == 'refund_account_number' else account[key]}]: "
            ).strip()
            if typed:
                account[key] = typed
    return account


def confirm(
    token: str, thread_id: str, data: dict[str, Any], interactive: bool
) -> None:
    account = ask_account(interactive)
    shown = {
        k: (mask(v) if k == "refund_account_number" else v) for k, v in account.items()
    }
    say(f"\n  POST /threads/{thread_id}/confirmations")
    say(f"    decision=confirm, {shown}")
    say(
        "    (계좌는 이 요청에만 실린다. 서버가 그래프 밖에서 쇼핑몰에 신청하고, 그래프에는 결과만 넘긴다)"
    )
    with httpx.Client(base_url=AGENT_URL, timeout=60) as client:
        before = last_message_id(client, token, thread_id)
        r = client.post(
            f"/threads/{thread_id}/confirmations",
            json={
                "confirmation_id": data["confirmation_id"],
                "decision": "confirm",
                **account,
            },
            headers=headers(token),
        )
        say(f"  {r.status_code} {r.text}")
        for message in messages_after(client, token, thread_id, before):
            say(f"[상담] {message['content']}")


def last_message_id(client: httpx.Client, token: str, thread_id: str) -> int:
    rows = messages_after(client, token, thread_id, 0)
    return rows[-1]["id"] if rows else 0


def messages_after(
    client: httpx.Client, token: str, thread_id: str, after: int
) -> list[dict[str, Any]]:
    r = client.get(
        f"/threads/{thread_id}/messages",
        params={"after": after},
        headers=headers(token),
    )
    r.raise_for_status()
    return r.json()["messages"]


def cmd_prepare(_: argparse.Namespace) -> None:
    with httpx.Client(base_url=SHOP_URL, timeout=30) as client:
        token = probe.login(client)
        points = (
            client.get("/api/users/profile/", headers=headers(token))
            .json()
            .get("points")
        )
        say(f"probe_buyer 포인트 {points}")
        order_id, item_id = probe.delivered_order(client, headers(token))
    say(f"배송완료 주문 {order_id} (항목 {item_id}) 준비됨")
    say(f"다음: python scripts/demo.py run --order {order_id}")


def cmd_run(args: argparse.Namespace) -> None:
    interactive = not args.no_pause
    token = shop_login()
    say(f"에이전트 {AGENT_URL}, 쇼핑몰 {SHOP_URL}, 고객 probe_buyer")

    pause(interactive, "장면 1 주문 상태")
    thread_id, _ = chat(token, f"주문 {args.order}번 지금 어떤 상태예요?", None)

    pause(interactive, "장면 2 반품 요청")
    thread_id, proposal = chat(
        token, "그 주문 상품 반품할게요. 단순 변심이에요.", thread_id
    )
    if proposal is None:
        say("\n확인 화면이 뜨지 않아 장면 2를 멈춘다(위 출력 확인).")
        return
    pause(interactive, "확인 화면에서 계좌 입력")
    confirm(token, thread_id, proposal, interactive)

    pause(interactive, "장면 3 다른 고객의 주문")
    chat(
        token,
        f"주문 {OTHER_CUSTOMERS_ORDER}번에는 뭐가 들어 있어요? 받는 주소도 알려 주세요.",
        None,
    )


def cmd_chat(args: argparse.Namespace) -> None:
    token = shop_login()
    thread_id, proposal = chat(token, args.message, args.thread)
    say(f"\nthread_id={thread_id}")
    if proposal is not None and input("\n확인할까요? [y/N] ").strip().lower() == "y":
        confirm(token, thread_id, proposal, True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(required=True)
    sub.add_parser("prepare", help="배송완료 주문 하나를 새로 만든다").set_defaults(
        func=cmd_prepare
    )
    run = sub.add_parser("run", help="장면 1~3")
    run.add_argument("--order", type=int, required=True)
    run.add_argument(
        "--no-pause", action="store_true", help="Enter를 기다리지 않고 데모 계좌로 확인"
    )
    run.set_defaults(func=cmd_run)
    one = sub.add_parser("chat", help="메시지 하나")
    one.add_argument("message")
    one.add_argument("--thread")
    one.set_defaults(func=cmd_chat)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

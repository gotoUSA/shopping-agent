"""쇼핑몰 실측: 한 반품 신청에 같은 주문 항목을 두 번 넣으면 주문 수량보다 많이 반품되는가.

`/verify` 2026-12-20, refuter 반례(같은 항목 두 줄은 줄마다 수량 검사를 통과)를 실제 쇼핑몰로 확인한다.
`probe_buyer` 계정으로 상품 1개짜리 주문을 배송 완료로 만들고, 그 항목을 수량 1로 두 줄 넣어 신청한 뒤
반품 상세의 항목과 환불 금액을 기록한다. 결과는 probes/results/에 남는다.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx

import shop_duplicate_return as probe


def main() -> None:
    with httpx.Client(base_url=probe.BASE, timeout=30) as client:
        token = probe.login(client)
        h = {"Authorization": f"Bearer {token}"}
        order_id, item_id = probe.delivered_order(client, h)
        order = client.get(f"/api/orders/{order_id}/", headers=h).json()
        body = {**probe.return_body(order_id, item_id)}
        body["items"] = [{"order_item_id": item_id, "quantity": 1}, {"order_item_id": item_id, "quantity": 1}]
        r = client.post("/api/returns/", json=body, headers=h)
        result = {
            "run_at": datetime.now().isoformat(timespec="seconds"),
            "order_id": order_id,
            "ordered": [{"id": i["id"], "quantity": i["quantity"], "subtotal": i.get("subtotal")} for i in order["order_items"]],
            "final_amount": order.get("final_amount"),
            "post_status": r.status_code,
            "post_body": r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text[:300],
        }
        if r.status_code in (200, 201):
            rid = r.json()["return"]["id"]
            d = client.get(f"/api/returns/{rid}/", headers=h).json()
            result["return_items"] = [{"quantity": i["quantity"], "subtotal": i.get("subtotal")} for i in d.get("return_items", [])]
            result["refund_amount"] = d.get("refund_amount")
    out = Path(__file__).with_name("results") / "shop_duplicate_item_return_run1.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

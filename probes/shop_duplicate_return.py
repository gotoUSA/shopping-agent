"""쇼핑몰 중복 반품 실측 (001 구현 순서 1, G8).

확인하는 것:
1. 같은 주문에 반품을 순서대로 두 번 신청하면 둘째가 400인지, 그 메시지가 무엇인지
2. 같은 주문에 반품을 동시에 여러 번 신청하면 몇 건이 생기는지 (TRIALS번 반복)
3. `GET /api/returns/` 응답으로 주문별 처리 중 반품을 찾을 수 있는지 (D2 대사)

환경: 쇼핑몰 로컬 스택(runserver + Docker DB, Redis + Celery 워커), 12-19 api-probe의
`probe_buyer` 계정과 상품 140. 주문을 배송 완료로 바꾸는 것은 로컬 DB를 직접 고친다
(쇼핑몰에 배송 완료 API가 없음, 12-19 probe2와 같은 방법).

실행: python probes/shop_duplicate_return.py <결과 JSON 경로> [동시 요청 수] [반복 횟수]
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import httpx

BASE = os.environ.get("SHOP_BASE_URL", "http://127.0.0.1:8000")
SHOP_DIR = os.environ.get("SHOP_DIR", "C:/Users/admin/Desktop/python/CRUD/myproject")
USERNAME = "probe_buyer"
# 기본값은 로컬 시험 계정(12-19 api-probe/probe_setup.py). 서버에서는 새 비밀번호를 환경변수로 준다(002 D7)
PASSWORD = os.environ.get("DEMO_SHOP_PASSWORD", "ProbePass!2026")
PRODUCT_ID = 140
SHIP = {
    "shipping_name": "프로브",
    "shipping_phone": "010-0000-0000",
    "shipping_postal_code": "12345",
    "shipping_address": "부산시 테스트로 1",
    "shipping_address_detail": "101호",
}
RET = {
    "type": "refund",
    "reason": "change_of_mind",
    "reason_detail": "중복 반품 실측",
    "refund_account_bank": "부산은행",
    "refund_account_number": "1234567890",  # 가짜 번호
    "refund_account_holder": "프로브",
}


def login(client: httpx.Client) -> str:
    r = client.post(
        "/api/auth/login/", json={"username": USERNAME, "password": PASSWORD}
    )
    r.raise_for_status()
    return r.json()["token"]["access"]


def set_delivered(order_id: int) -> None:
    code = (
        "from shopping.models import Order; o=Order.objects.get(id=%d); "
        "o.status='delivered'; o.save(update_fields=['status'])" % order_id
    )
    subprocess.run(
        [f"{SHOP_DIR}/.venv/Scripts/python", "manage.py", "shell", "-c", code],
        cwd=SHOP_DIR,
        check=True,
        capture_output=True,
        env={**os.environ, "DATABASE_HOST": "localhost"},
    )


def delivered_order(client: httpx.Client, h: dict) -> tuple[int, int]:
    client.post(
        "/api/cart/add_item/", json={"product_id": PRODUCT_ID, "quantity": 1}, headers=h
    )
    r = client.post("/api/orders/", json={**SHIP, "use_points": 4000}, headers=h)
    r.raise_for_status()
    oid = r.json()["order_id"]
    for _ in range(30):
        od = client.get(f"/api/orders/{oid}/", headers=h).json()
        if od.get("status") != "pending":
            break
        time.sleep(1)
    r = client.post("/api/payments/points-only/", json={"order_id": oid}, headers=h)
    if r.status_code >= 400:
        raise RuntimeError(f"points-only {r.status_code} {r.text[:200]}")
    od = client.get(f"/api/orders/{oid}/", headers=h).json()
    set_delivered(oid)
    return oid, od["order_items"][0]["id"]


def return_body(oid: int, item: int) -> dict:
    return {**RET, "order_id": oid, "items": [{"order_item_id": item, "quantity": 1}]}


def all_returns(client: httpx.Client, h: dict) -> list[dict]:
    out, url = [], "/api/returns/"
    while url:
        d = client.get(url, headers=h).json()
        if isinstance(d, list):
            return d
        out.extend(d.get("results", []))
        url = d.get("next")
        if url and url.startswith(BASE):
            url = url[len(BASE) :]
    return out


def returns_for(client: httpx.Client, h: dict, order_id: int) -> list[dict]:
    # 반품 목록 항목에는 주문 id가 없고(order_number만), 주문 상세에는 order_number가 없다
    # (2026-12-20 실측). 그래서 반품 상세의 order_info.id로 맞춘다.
    out = []
    for r in all_returns(client, h):
        d = client.get(f"/api/returns/{r['id']}/", headers=h).json()
        if (d.get("order_info") or {}).get("id") == order_id:
            out.append(d)
    return out


def concurrent_posts(token: str, body: dict, n: int) -> list[tuple[int, str]]:
    barrier = threading.Barrier(n)
    results: list[tuple[int, str]] = [(0, "")] * n

    def worker(i: int) -> None:
        with httpx.Client(base_url=BASE, timeout=30) as c:
            barrier.wait()
            r = c.post(
                "/api/returns/", json=body, headers={"Authorization": f"Bearer {token}"}
            )
            results[i] = (r.status_code, r.text[:200])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def main() -> None:
    out_path = sys.argv[1]
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    trials = int(sys.argv[3]) if len(sys.argv) > 3 else 5
    report: dict = {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "base": BASE,
        "n": n,
    }
    with httpx.Client(base_url=BASE, timeout=30) as client:
        token = login(client)
        h = {"Authorization": f"Bearer {token}"}

        oid, item = delivered_order(client, h)
        r1 = client.post("/api/returns/", json=return_body(oid, item), headers=h)
        r2 = client.post("/api/returns/", json=return_body(oid, item), headers=h)
        found = returns_for(client, h, oid)
        report["sequential"] = {
            "order_id": oid,
            "first": [r1.status_code, r1.text[:300]],
            "second": [r2.status_code, r2.text[:300]],
            "returns_for_order": len(found),
            "list_item_keys": sorted(found[0].keys()) if found else [],
            "list_item_sample": {
                k: found[0].get(k)
                for k in ("id", "return_number", "status", "type")
            }
            if found
            else {},
        }
        print("sequential", json.dumps(report["sequential"], ensure_ascii=False))

        report["concurrent"] = []
        for t in range(trials):
            oid, item = delivered_order(client, h)
            res = concurrent_posts(token, return_body(oid, item), n)
            created = len(returns_for(client, h, oid))
            row = {
                "trial": t + 1,
                "order_id": oid,
                "statuses": [s for s, _ in res],
                "returns_for_order": created,
                "non_201_bodies": sorted({b for s, b in res if s != 201}),
            }
            report["concurrent"].append(row)
            print("concurrent", json.dumps(row, ensure_ascii=False))

    report["concurrent_duplicates"] = sum(
        1 for r in report["concurrent"] if r["returns_for_order"] > 1
    )
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("duplicates", report["concurrent_duplicates"], "of", trials)


if __name__ == "__main__":
    main()

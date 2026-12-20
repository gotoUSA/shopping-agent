"""쇼핑몰 반품 번호 충돌 실측: 서로 다른 주문의 반품을 동시에 신청 (001 구현 순서 1 보충).

shop_duplicate_return.py에서 같은 주문 동시 신청의 둘째가 반품 번호 유니크 위반 500으로
실패했다. 이것이 같은 주문 중복 검사 때문인지, 주문과 상관없는 번호 충돌인지 가른다.

실행: python probes/shop_return_number_collision.py <결과 JSON 경로> [반복 횟수]
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone

import httpx

from shop_duplicate_return import BASE, delivered_order, login, return_body


def main() -> None:
    out_path = sys.argv[1]
    trials = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    rows = []
    with httpx.Client(base_url=BASE, timeout=30) as client:
        token = login(client)
        h = {"Authorization": f"Bearer {token}"}
        for t in range(trials):
            a = delivered_order(client, h)
            b = delivered_order(client, h)
            barrier = threading.Barrier(2)
            res: list = [None, None]

            def worker(i: int, order: tuple[int, int]) -> None:
                with httpx.Client(base_url=BASE, timeout=30) as c:
                    barrier.wait()
                    r = c.post("/api/returns/", json=return_body(*order), headers=h)
                    res[i] = r.status_code

            ts = [threading.Thread(target=worker, args=(i, o)) for i, o in enumerate((a, b))]
            for th in ts:
                th.start()
            for th in ts:
                th.join()
            row = {"trial": t + 1, "orders": [a[0], b[0]], "statuses": res}
            rows.append(row)
            print(json.dumps(row))
    report = {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "rows": rows,
        "trials_with_500": sum(1 for r in rows if 500 in r["statuses"]),
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("trials_with_500", report["trials_with_500"], "of", trials)


if __name__ == "__main__":
    main()

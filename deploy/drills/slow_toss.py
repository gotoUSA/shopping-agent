"""Make Toss answer after 25 s for five minutes while customers keep paying (002 B6).

    python deploy/drills/slow_toss.py off --shop-tag <tag> --out docs/drills/results/B6_local_off_run1.json
    python deploy/drills/slow_toss.py on  --shop-tag <tag> --out docs/drills/results/B6_local_on_run1.json

``off`` and ``on`` are the shop's own switch for its circuit breaker; everything else is
the same. Toss is the fake one in baldur_check/mock_server.py, so the result says how the
shop behaves, not how the real Toss does. The shop gives up on a confirmation after 20 s,
but the fake approves it at 25 s all the same.

One payment is sent every few seconds: before the outage, during it and after it. Attempts
are read from the worker's log, the outcome from the shop's database, and what was really
approved from the fake Toss. All times are the containers' clock.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from common import CHECK, DRILLS, compose, create_orders, log, now_iso, redis_cli, save, sql, wait_for
from crash import MOCK, containers_clock, control

FILES = [*CHECK, "-f", str(DRILLS / "compose.toss.yml")]
PRODUCT = 52
SLOW_SECONDS = 25
WORKERS = 2  # worker_external --concurrency
BREAKER_DB = 6
GIVE_UP_SECONDS = 1200
FINISHED = ("paid", "payment_failed")
ATTEMPT = re.compile(r"^(\S+Z) .*Toss API 호출 (시작|성공|실패): order_id=(\d+)")
BREAKER = re.compile(r"^(\S+Z) .*CB state changed: service=toss_confirm, cell_id=[^,]*, (\w+ -> \w+)")


def epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp[:26].rstrip("Z") + "+00:00").timestamp()


def mock(path: str) -> Any:
    return json.load(urllib.request.urlopen(f"{MOCK}{path}"))


def overlap(start: float, end: float, window: tuple[float, float]) -> float:
    return max(0.0, min(end, window[1]) - max(start, window[0]))


def summary(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"median": round(statistics.median(values), 1), "max": round(max(values), 1), "count": len(values)}


def start_workers(breaker: str) -> None:
    os.environ["TOSS_BREAKER"] = {"off": "false", "on": "true"}[breaker]
    compose("up", "-d", "--wait", "db", "redis", files=FILES)
    for queue in ("order_processing", "external_api", "payment_critical"):
        if redis_cli("LLEN", queue) != "0":
            raise SystemExit(f"the {queue} queue is not empty: finish or clear that first")
    if redis_cli("HLEN", "unacked") != "0":
        raise SystemExit("a worker still holds jobs: finish or clear them first")
    redis_cli("FLUSHDB", db=BREAKER_DB)
    # New processes each time: a breaker is also kept in the memory of the process.
    compose("up", "-d", "--no-deps", "--force-recreate", "mock", "worker", "worker_external", files=FILES)
    for service in ("worker", "worker_external"):
        if (url := compose("exec", "-T", service, "printenv", "TOSS_BASE_URL", files=FILES).strip()) != "http://mock:8400":
            raise SystemExit(f"{service} would call {url}")
    ping = ("exec", "-T", "worker", "celery", "-A", "myproject", "inspect", "ping")
    wait_for("both workers", lambda: "2 nodes online" in compose(*ping, files=FILES, check=False), 90)
    wait_for("the fake Toss", lambda: mock("/control"), 30)


def make_orders(count: int) -> list[int]:
    ids = [order["order"] for order in create_orders([PRODUCT], count)]
    wait_for("the orders", lambda: sql(
        f"SELECT count(*) FROM shopping_orders WHERE status='confirmed' AND id IN ({','.join(map(str, ids))})"
    ) == [[str(count)]], 120)
    return ids


def pay(ids: list[int], every: float, lead: float, outage: float) -> tuple[list[dict[str, Any]], tuple[float, float]]:
    """Send every payment; Toss is slow from ``lead`` seconds after the first for ``outage`` seconds."""
    process = subprocess.Popen(
        ["docker", "compose", *FILES, "run", "--rm", "--no-deps", "-T", "shop", "python", "-", str(every),
         ",".join(map(str, ids))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
    )
    process.stdin.write((DRILLS / "shop_payments.py").read_text(encoding="utf-8"))
    process.stdin.close()
    lines = (json.loads(line) for line in process.stdout if line.startswith(('{"ready"', '{"order"')))
    if next(lines, None) is None:
        raise RuntimeError("the payments did not start")
    try:
        time.sleep(lead)
        began = containers_clock()
        control(toss_delay=SLOW_SECONDS)
        log("Toss is slow")
        time.sleep(outage)
    finally:
        control(toss_delay=0)
    ended = containers_clock()
    log("Toss is back")
    sent = list(lines)
    process.wait(timeout=60)
    if len(sent) != len(ids):
        raise RuntimeError(f"sent {len(sent)} of {len(ids)} payments")
    return sent, (began, ended)


def outcomes(ids: list[int]) -> dict[int, dict[str, Any]]:
    """The state of each order and payment, and when the shop recorded the end of it."""
    rows = sql(f"""
        SELECT o.id, o.status, p.status, (
          SELECT min(extract(epoch FROM l.created_at)) FROM shopping_payment_logs l WHERE l.payment_id = p.id
          AND (l.message = '결제 승인 완료' OR l.log_type = 'rollback'))
        FROM shopping_orders o JOIN shopping_payment p ON p.order_id = o.id
        WHERE o.id IN ({','.join(map(str, ids))})""")
    return {int(i): {"order_status": o, "payment_status": p, "ended": float(t) if t else None} for i, o, p, t in rows}


def attempts(since: str, ids: set[int]) -> tuple[dict[int, list[list[float]]], list[dict[str, Any]]]:
    """Per order, the start and end of each time a worker took it; and the breaker's changes."""
    spans: dict[int, list[list[float]]] = {i: [] for i in ids}
    changes = []
    logs = compose("logs", "--no-log-prefix", "--timestamps", "--since", since, "worker_external", files=FILES)
    for line in logs.splitlines():
        if (found := ATTEMPT.match(line)) and int(found[3]) in spans:
            at, what, order = epoch(found[1]), found[2], int(found[3])
            if what == "시작":
                spans[order].append([at])
            elif len(spans[order][-1]) == 1:
                spans[order][-1].append(at)
        elif found := BREAKER.match(line):
            changes.append({"at": epoch(found[1]), "change": found[2]})
    return spans, changes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("breaker", choices=("off", "on"))
    parser.add_argument("--shop-tag", required=True, help="an image with the breaker, from deploy/build.sh shop")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--every", type=float, default=5, help="seconds between payments")
    parser.add_argument("--lead", type=float, default=30)
    parser.add_argument("--outage", type=float, default=300)
    parser.add_argument("--tail", type=float, default=120)
    args = parser.parse_args()
    os.environ["SHOP_TAG"] = args.shop_tag

    since = now_iso()
    start_workers(args.breaker)
    ids = make_orders(round((args.lead + args.outage + args.tail) / args.every))
    log(f"{len(ids)} orders are ready to be paid")
    sent, outage = pay(ids, args.every, args.lead, args.outage)
    log("all payments sent; waiting for the last to end")
    deadline = time.monotonic() + GIVE_UP_SECONDS
    while time.monotonic() < deadline:
        ends = outcomes(ids)
        if all(e["order_status"] in FINISHED for e in ends.values()):
            break
        time.sleep(3)
    ends = outcomes(ids)

    spans, changes = attempts(since, set(ids))
    approved = set(mock("/toss/payments"))
    rows = []
    for payment in sent:
        i, at = payment["order"], payment["sent"]
        end = ends[i]
        rows.append({
            "order": i,
            "sent": round(at - outage[0], 1),
            "phase": "before" if at < outage[0] else "during" if at < outage[1] else "after",
            "attempts": [[round(t - outage[0], 1) for t in span] for span in spans[i]],
            "waited_for_a_worker": round(spans[i][0][0] - at, 1) if spans[i] else None,
            "seconds_to_the_end": round(end["ended"] - at, 1) if end["ended"] else None,
            "order_status": end["order_status"],
            "payment_status": end["payment_status"],
            "approved_by_toss": payment["key"] in approved,
        })
    busy = [span for group in spans.values() for span in group if len(span) == 2]
    calls = mock("/toss/calls")

    def of(phase: str) -> dict[str, Any]:
        group = [r for r in rows if r["phase"] == phase]
        return {
            "payments": len(group),
            "paid": sum(r["order_status"] == "paid" for r in group),
            "rolled_back": sum(r["order_status"] == "payment_failed" for r in group),
            "left_in_progress": sum(r["payment_status"] == "in_progress" for r in group),
            "approved_by_toss_but_rolled_back": sum(
                r["approved_by_toss"] and r["order_status"] == "payment_failed" for r in group),
            "waited_for_a_worker": summary([r["waited_for_a_worker"] for r in group if r["attempts"]]),
            "seconds_to_the_end": summary([r["seconds_to_the_end"] for r in group if r["seconds_to_the_end"] is not None]),
        }

    result = {
        "started": since,
        "breaker": args.breaker,
        "toss": "fake (deploy/baldur_check/mock_server.py)",
        "shop_tag": args.shop_tag,
        "conditions": {"seconds_between_payments": args.every, "lead": args.lead, "outage": round(outage[1] - outage[0], 1),
                       "tail": args.tail, "toss_answers_after": SLOW_SECONDS, "worker_processes": WORKERS},
        "worker_seconds_busy_during_outage": round(sum(overlap(*span, outage) for span in busy), 1),
        "worker_seconds_available_during_outage": round(WORKERS * (outage[1] - outage[0]), 1),
        "attempts": {
            "all": sum(len(group) for group in spans.values()),
            "reached_toss": len(calls),
            "without_an_end_in_the_log": sum(len(span) == 1 for group in spans.values() for span in group),
        },
        "breaker_changes": [{"at": round(c["at"] - outage[0], 1), "change": c["change"]} for c in changes],
        "total": {
            key: sum(of(phase)[key] for phase in ("before", "during", "after"))
            for key in ("payments", "paid", "rolled_back", "left_in_progress", "approved_by_toss_but_rolled_back")
        },
        "sent_before": of("before"),
        "sent_during": of("during"),
        "sent_after": of("after"),
        "payments": rows,
    }
    save(args.out, result)
    print(json.dumps({k: v for k, v in result.items() if k != "payments"}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

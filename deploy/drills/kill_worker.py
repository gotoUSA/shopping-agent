"""Kill the order worker while it works on an order (002 E3, E4).

    python deploy/drills/kill_worker.py child     --out docs/drills/results/E3_local_run1.json
    python deploy/drills/kill_worker.py container --out docs/drills/results/E4_local_run1.json

An order normally takes well under a second. To kill it half way, the row of its second
product is locked from the outside (FOR NO KEY UPDATE: it stops the worker but not the
cart), so the worker stops after it has already taken the first product from stock (not
committed yet). Then:

- ``child`` (E3): SIGKILL to the pool process that holds the order;
- ``container`` (E4): ``docker kill`` of the whole worker, then start it again. A second
  order made right after shows that the worker works while the first one waits.

The lock is released right after the kill. The time counts from just before the kill
command, so it includes about a second of `docker exec`; `worker_log` has the worker's own
times for the short waits of E3.

``--republish`` (E4 only): meanwhile run the shop's own republish_stalled_orders every two
minutes, as its Beat would. The whole of Beat would also cancel old unpaid orders (002 D4).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import threading
import time
from pathlib import Path

from common import SERVER, compose, create_orders, log, now_iso, redis_cli, save, sql, wait_for

FIRST, SECOND = 52, 53  # the worker takes products in id order
LOCK_NAME = "drill_lock"
# E4 waits for the shop's visibility_timeout, 3600 s; the margin shows a miss as one.
GIVE_UP_SECONDS = {"child": 300, "container": 4500}
REPUBLISH, REPUBLISH_EVERY_SECONDS = "shopping.tasks.order_tasks.republish_stalled_orders", 120


def stock() -> dict[str, int]:
    return {pid: int(n) for pid, n in sql(f"SELECT id, stock FROM shopping_product WHERE id IN ({FIRST},{SECOND})")}


def status(order: int) -> str:
    return sql(f"SELECT status FROM shopping_orders WHERE id={order}")[0][0]


def order_result(order: int, since: str) -> dict:
    items = sql(f"SELECT product_id, quantity FROM shopping_order_items WHERE order_id={order} ORDER BY 1")
    logs = compose("logs", "--no-log-prefix", "--since", since, "worker")
    return {
        "order": order,
        "status": status(order),
        "items": [[int(p), int(q)] for p, q in items],
        "times_started": logs.count(f"주문 무거운 작업 시작: order_id={order}\n"),
        "worker_log": [
            line[:200] for line in logs.splitlines()
            if line.endswith(f"order_id={order}") or "exited with 'signal 9" in line
        ],
        "times_finished": logs.count(f"주문 무거운 작업 완료: order_id={order}\n"),
    }


def active_jobs() -> list[dict]:
    """What the order worker is running now, with the pool process that runs it."""
    out = compose("exec", "-T", "worker", "celery", "-A", "myproject", "inspect", "active", "--json")
    replies = json.loads(next(line for line in out.splitlines() if line.startswith('{"')))
    return [job for name, jobs in replies.items() if name.startswith("main@") for job in jobs]


def republish_like_beat(stop: threading.Event) -> None:
    while not stop.wait(REPUBLISH_EVERY_SECONDS):
        compose("exec", "-T", "shop", "celery", "-A", "myproject", "call", REPUBLISH,
                "--queue", "order_processing", check=False)
        log("asked for the stalled orders to be sent again")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("target", choices=GIVE_UP_SECONDS)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--give-up", type=float, help="seconds; for trying the script out")
    parser.add_argument("--republish", action="store_true")
    args = parser.parse_args()
    give_up = args.give_up or GIVE_UP_SECONDS[args.target]

    if redis_cli("LLEN", "order_processing") != "0" or redis_cli("HLEN", "unacked") != "0":
        raise SystemExit("the order queue is not empty: finish or clear that first")
    before = stock()
    started_at = now_iso()
    lock = subprocess.Popen(
        ["docker", "compose", *SERVER, "exec", "-T", "-e", f"PGAPPNAME={LOCK_NAME}", "db", "psql", "-U",
         "shopping_user", "-d", "shopping_db", "-c",
         f"BEGIN; SELECT id FROM shopping_product WHERE id={SECOND} FOR NO KEY UPDATE; SELECT pg_sleep(600)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        wait_for("the lock", lambda: sql(
            f"SELECT 1 FROM pg_stat_activity WHERE application_name='{LOCK_NAME}' AND wait_event='PgSleep'"), 10)
        order = create_orders([FIRST, SECOND], 1)[0]
        wait_for("the worker at the locked product", lambda: sql(
            "SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE '%shopping_product%'"), 30)
        log(f"order {order['order']} is half way, unacked={redis_cli('HLEN', 'unacked')}")
        if args.target == "child":
            pid = next(t["worker_pid"] for t in active_jobs() if t["kwargs"].get("order_id") == order["order"])
            killed = time.time()
            compose("exec", "-T", "worker", "sh", "-c", f"kill -9 {pid}")
        else:
            killed = time.time()
            compose("kill", "worker")
        log(f"killed the {args.target}")
    finally:
        sql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name='{LOCK_NAME}'")
        lock.wait(timeout=30)

    second = None
    if args.target == "container":
        compose("start", "worker")
        restarted = time.time()
        second = create_orders([FIRST, SECOND], 1)[0]
        wait_for("the second order", lambda: status(second["order"]) != "pending", 60)
        second_done = time.time()
        log(f"worker is back, order {second['order']} done; waiting for order {order['order']}")
    done = threading.Event()
    if args.republish:
        threading.Thread(target=republish_like_beat, args=(done,), daemon=True).start()

    try:
        wait_for("the killed order", lambda: status(order["order"]) != "pending", give_up,
                 0.2 if args.target == "child" else 2)
        finished = time.time()
    except TimeoutError:
        finished = None
    done.set()
    time.sleep(3)  # let the worker acknowledge the job
    after = stock()
    result = {
        "started": started_at,
        "target": args.target,
        "republish": args.republish,
        "seconds_from_kill_to_done": round(finished - killed, 1) if finished else None,
        "seconds_from_order_to_done": round(finished - order["at"], 1) if finished else None,
        "killed_order": order_result(order["order"], started_at),
        "stock_before": before,
        "stock_after": after,
        "stock_taken": {p: before[p] - after[p] for p in before},
        "stock_expected": 1 if second is None else 2,
        "left_in_queue": int(redis_cli("LLEN", "order_processing")),
        "left_unacknowledged": int(redis_cli("HLEN", "unacked")),
    }
    if second:
        result["second_order"] = order_result(second["order"], started_at) | {
            "seconds_from_order_to_done": round(second_done - second["at"], 1),
            "seconds_from_kill_to_worker_start": round(restarted - killed, 1),
        }
    save(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

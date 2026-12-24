"""Shared by the drill scripts: docker compose, the database, Redis, the result file."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

DEPLOY = Path(__file__).resolve().parents[1]
DRILLS = Path(__file__).resolve().parent
PROJECT = "shopping-agent"
SERVER = ["-f", str(DEPLOY / "compose.yml")]
CHECK = [*SERVER, "-f", str(DEPLOY / "baldur_check" / "compose.yml")]

# Windows consoles are not UTF-8; the shop's names are Korean.
sys.stdout.reconfigure(encoding="utf-8")


def run(*command: str, stdin: str | None = None, check: bool = True) -> str:
    done = subprocess.run(
        command, input=stdin, capture_output=True, encoding="utf-8", errors="replace"
    )
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(command)[:300]}\n{done.stdout[-1500:]}\n{done.stderr[-3000:]}")
    return done.stdout


def compose(*args: str, files: Sequence[str] = SERVER, stdin: str | None = None, check: bool = True) -> str:
    return run("docker", "compose", *files, *args, stdin=stdin, check=check)


def sql(query: str) -> list[list[str]]:
    out = compose("exec", "-T", "db", "psql", "-U", "shopping_user", "-d", "shopping_db", "-AtF", "|", "-c", query)
    return [line.split("|") for line in out.splitlines() if line]


def redis_cli(*args: str, db: int = 0) -> str:
    return compose("exec", "-T", "redis", "redis-cli", "-n", str(db), *args).strip()


def log(message: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {message}", flush=True)


def wait_for(what: str, ready: Callable[[], Any], timeout: float, every: float = 0.5) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := ready():
            return value
        time.sleep(every)
    raise TimeoutError(f"{what}: not within {timeout:.0f} s")


# The shop's Beat runs this every two minutes. The whole of Beat would also cancel old
# unpaid orders (002 D4), so the drills call this one task by hand.
REPUBLISH, REPUBLISH_EVERY_SECONDS = "shopping.tasks.order_tasks.republish_stalled_orders", 120


def republish_stalled_orders() -> None:
    compose("exec", "-T", "shop", "celery", "-A", "myproject", "call", REPUBLISH,
            "--queue", "order_processing", check=False)
    log("asked for the stalled orders to be sent again")


def must_be_the_server() -> None:
    """For drills that would hurt a PC. infra/user_data.sh.tftpl writes this file."""
    if not Path("/etc/shopping-agent.conf").exists():
        raise SystemExit("this is not the server")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def save(path: Path, result: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    log(f"saved {path}")


# The shop's own order code, run in a container of the shop's image. The API would
# stop at 10 orders a minute; the service call behind it is the same.
@contextmanager
def orders(products: Sequence[int], count: int, per_second: float = 20) -> Iterator[subprocess.Popen[str]]:
    """Create orders one after another; each prints one JSON line as it is accepted."""
    process = subprocess.Popen(
        ["docker", "compose", *SERVER, "run", "--rm", "--no-deps", "-T", "shop", "python", "-", str(count),
         str(per_second), ",".join(map(str, products))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
    )
    process.stdin.write((DRILLS / "shop_orders.py").read_text(encoding="utf-8"))
    process.stdin.close()
    try:
        yield process
    finally:
        process.wait(timeout=120)


def order_lines(process: subprocess.Popen[str]) -> Iterator[dict[str, Any]]:
    for line in process.stdout:
        if line.startswith('{"order"'):
            yield json.loads(line)


def create_orders(products: Sequence[int], count: int, per_second: float = 20) -> list[dict[str, Any]]:
    with orders(products, count, per_second) as process:
        made = list(order_lines(process))
    if len(made) != count or not all(o["queued"] for o in made):
        raise RuntimeError(f"wanted {count} queued orders, got {made[-3:]} ({len(made)})")
    return made

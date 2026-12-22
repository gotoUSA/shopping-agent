"""On the PC: break the server in one way after another, and time what Slack is told (003 D10).

    python deploy/drills/server_alerts.py --url https://<host> --out docs/drills/results/alert_server_run1.json \
        shop agent worker db redis disk off

A container is stopped until the alert has been sent, the disk is full for DISK_SECONDS,
``off`` stops the whole instance. "Sent" means that Slack answered 200, from the log of the
Lambda function; that the message is in the channel has to be looked at there. Before
``disk``, make a dump: deploy/server/backup.sh. Needs `aws login`.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
from common import log, now_iso, save, wait_for
from from_pc import ON_SERVER, Server, aws, server_clock_ahead

LOG_GROUP = "/aws/lambda/shopping-agent-alert"
PROMISED_SECONDS = 300
GIVE_UP_SECONDS = 420  # then it is put right anyway
DISK_SECONDS = 360
CONTAINERS = ("shop", "agent", "worker", "worker_external", "db", "redis", "web", "caddy")
FILL_RESULT = "docs/drills/results/alert_server_disk_fill.json"


def sent_since(moment: float) -> list[dict[str, Any]]:
    events = aws("logs", "filter-log-events", "--log-group-name", LOG_GROUP, "--start-time", str(int(moment * 1000)),
                 "--filter-pattern", '{ $.sent = "*" }')["events"]
    return [json.loads(e["message"]) | {"logged": e["timestamp"] / 1000} for e in events]


def wait_sent(what: str, since: float, seconds: float = GIVE_UP_SECONDS) -> dict[str, Any] | None:
    try:
        return wait_for(what, lambda: next((s for s in sent_since(since) if s["sent"] == what), None), seconds, 5)
    except TimeoutError as exc:
        log(str(exc))
        return None


def container(server: Server, name: str) -> tuple[float, float]:
    def compose(verb: str) -> float:
        return float(server.run(f"{ON_SERVER}date +%s.%N && docker compose -f deploy/compose.yml {verb} {name}").split()[0])

    broken = compose("stop")
    try:
        wait_sent("broken", broken)
    finally:
        fixed = compose("start")
    return broken, fixed


def disk(server: Server) -> tuple[float, float]:
    # Its own unit, which gives the disk back even if this PC is gone.
    server.run(f"{ON_SERVER}systemctl reset-failed drill-fill 2>/dev/null; systemd-run --unit=drill-fill -p OOMPolicy=continue "
               "--setenv=HOME=/root --setenv=PYTHONUNBUFFERED=1 --working-directory=/opt/shopping-agent "
               f"/opt/drills/bin/python deploy/drills/fill.py disk --hold-seconds {DISK_SECONDS} --out {FILL_RESULT}")

    def said(text: str) -> float | None:
        lines = server.run(f"journalctl -u drill-fill --since -20min -o short-unix --no-pager | grep '{text}' | tail -1 || true")
        found = re.match(r"\d+\.\d+", lines)
        return float(found[0]) if found else None

    broken = wait_for("a full disk", lambda: said("MB taken"), 120, 5)
    log("disk full")
    time.sleep(DISK_SECONDS)
    return broken, wait_for("the disk given back", lambda: said(" released"), 120, 5)


def off(server: Server, ahead: float) -> tuple[float, float]:
    broken = time.time() + ahead
    aws("ec2", "stop-instances", "--instance-ids", server.id)
    try:
        wait_sent("broken", broken)
    finally:
        def state() -> str:
            return aws("ec2", "describe-instances", "--instance-ids", server.id, "--query", "Reservations[0].Instances[0].State.Name")

        wait_for("the instance stopped", lambda: state() == "stopped", 300, 3)
        fixed = time.time() + ahead
        aws("ec2", "start-instances", "--instance-ids", server.id)
    return broken, fixed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("what", nargs="+", choices=(*CONTAINERS, "disk", "off"))
    args = parser.parse_args()

    server, results = Server(), []
    with httpx.Client(base_url=args.url, timeout=5) as client:
        ahead = server_clock_ahead(client)
    for what in args.what:
        log(f"--- {what}")
        started = now_iso()
        if what == "disk":
            broken, fixed = disk(server)
        elif what == "off":
            broken, fixed = off(server, ahead)
        else:
            broken, fixed = container(server, what)
        wait_sent("fixed", fixed)
        time.sleep(75)  # one more run, to see that nothing else is sent
        sent = sent_since(broken)
        first = {kind: next((s for s in sent if s["sent"] == kind), None) for kind in ("broken", "fixed")}
        alert = round(first["broken"]["logged"] - broken, 1) if first["broken"] else None
        results.append({
            "what": what, "started": started, "broken_seconds": round(fixed - broken, 1),
            "seconds_to_alert": alert, "in_time": alert is not None and alert <= PROMISED_SECONDS,
            "seconds_from_repair_to_all_clear": round(first["fixed"]["logged"] - fixed, 1) if first["fixed"] else None,
            "sent": sent,
        })  # fmt: skip
        log(json.dumps({k: v for k, v in results[-1].items() if k != "sent"}) + f" messages={len(sent)}"
            f" problems={[s['problems'] for s in sent]}")
        save(args.out, {"server_clock_ahead_seconds": ahead, "drills": results})


if __name__ == "__main__":
    main()

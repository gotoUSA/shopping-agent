"""On the PC: take the server down, and time how long it is gone (002 E5, E6, B3).

    python deploy/drills/from_pc.py --url https://<host> reboot --out docs/drills/results/E6_server_run1.json
    python deploy/drills/from_pc.py --url https://<host> cut orders default --out docs/drills/results/E5_server_default_run1.json

- ``reboot`` (E6): `systemctl reboot`.
- ``cut`` (E5, B3): server_crash.py on the server cuts its power. After the reboot it also
  counts the jobs, and the times are added to its result.

Nobody touches the server until /healthz has answered 200 for SETTLE_SECONDS. The moment it
went down is noted by the server, the answers by this PC; the difference between the two
clocks comes from the Date header, to about 0.2 s. Needs `aws login`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx
from common import log, now_iso, run, save, wait_for

INSTANCE_NAME = "shopping-agent"
SETTLE_SECONDS = 10
DOWN_WITHIN, UP_WITHIN = (
    900,
    600,
)  # the default settings wait up to 400 s for a snapshot
ON_SERVER = "cd /opt/shopping-agent && export HOME=/root && "
PYTHON = "/opt/drills/bin/python deploy/drills/server_crash.py"
# One line per container, and since when the machine and each of them has been up.
AFTER = """
echo boot $(date -d "$(uptime -s)" +%s)
docker ps -a --filter label=com.docker.compose.project=shopping-agent --format '{{.Names}}' | sort | while read -r n; do
  echo container "$n" $(docker inspect -f '{{.State.Running}} {{.State.StartedAt}} {{.RestartCount}}' "$n"); done
"""


def aws(*args: str) -> Any:
    exe = shutil.which("aws") or str(
        Path(os.environ["LOCALAPPDATA"]) / "Programs/Amazon/AWSCLIV2/aws.exe"
    )
    os.environ.setdefault("AWS_CLI_OUTPUT_ENCODING", "utf-8")  # else Korean breaks on Windows
    return json.loads(run(exe, *args, "--output", "json"))


class Server:
    def __init__(self) -> None:
        found = aws(
            "ec2",
            "describe-instances",
            "--filters",
            f"Name=tag:Name,Values={INSTANCE_NAME}",
            "Name=instance-state-name,Values=running",
            "--query",
            "Reservations[].Instances[].InstanceId",
        )
        if len(found) != 1:
            raise SystemExit(f"expected one running server, found {found}")
        self.id = found[0]

    def send(self, script: str, seconds: int = 1200) -> str:
        # base64: quotes and line breaks would not survive the way there.
        line = f"echo {base64.b64encode(script.encode()).decode()} | base64 -d | bash"
        return aws(
            "ssm",
            "send-command",
            "--document-name",
            "AWS-RunShellScript",
            "--instance-ids",
            self.id,
            "--parameters",
            json.dumps({"commands": [line], "executionTimeout": [str(seconds)]}),
        )["Command"]["CommandId"]

    def answer(self, command: str) -> dict[str, str] | None:
        try:
            got = aws(
                "ssm",
                "get-command-invocation",
                "--command-id",
                command,
                "--instance-id",
                self.id,
            )
        except RuntimeError:  # just sent: not there yet
            return None
        return None if got["Status"] in ("Pending", "InProgress", "Delayed") else got

    def run(self, script: str, seconds: int = 1200) -> str:
        command = self.send(script, seconds)
        got = wait_for(
            "the server's answer", lambda: self.answer(command), seconds + 60, 2
        )
        if got["Status"] != "Success":
            raise RuntimeError(
                f"{got['Status']}: {got['StandardOutputContent'][-1500:]}\n{got['StandardErrorContent'][-1500:]}"
            )
        return got["StandardOutputContent"]


def server_clock_ahead(client: httpx.Client) -> float:
    """Seconds the server's clock is ahead of this one. The header has whole seconds, so ask
    at many points of a second and keep what fits all answers."""
    low, high = float("-inf"), float("inf")
    for _ in range(25):
        sent = time.time()
        date = parsedate_to_datetime(client.get("/healthz").headers["date"]).timestamp()
        low, high = max(low, date - time.time()), min(high, date + 1 - sent)
        time.sleep(0.13)
    return round((low + high) / 2, 2)


def watch(client: httpx.Client) -> tuple[float, float, dict[str, int]]:
    """(first failure, first of the lasting 200s, what was answered in between)."""
    down = up = None
    seen: dict[str, int] = {}
    limit = time.monotonic() + DOWN_WITHIN
    while time.monotonic() < limit:
        at = time.time()
        try:
            answer = str(client.get("/healthz").status_code)
        except httpx.HTTPError as exc:
            answer = type(exc).__name__
        if answer == "200":
            if down and not up:
                up = at
            if up and at - up >= SETTLE_SECONDS:
                return down, up, seen
        else:
            if not down:
                down, limit = at, time.monotonic() + UP_WITHIN
                log(f"the server is gone ({answer})")
            up = None
            seen[answer] = seen.get(answer, 0) + 1
        time.sleep(0.3)
    raise TimeoutError(
        "the server did not go down" if not down else "the server did not come back"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    sub = parser.add_subparsers(dest="how", required=True)
    for how in ("reboot", "cut"):
        one = sub.add_parser(how)
        if how == "cut":
            one.add_argument("what", choices=("orders", "dlq"))
            one.add_argument("mode", choices=("default", "appendonly"))
            one.add_argument("--republish", action="store_true", help="orders only: see crash.py")
        one.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    server, started = Server(), now_iso()
    with httpx.Client(base_url=args.url, timeout=2) as client:
        ahead = server_clock_ahead(client)
        if args.how == "reboot":
            server.send(
                "date +%s.%N > /var/lib/shopping-agent/reboot_at; sync; systemctl reboot"
            )
        else:
            # Its own unit: it has to go on when this command has been answered.
            server.run(
                f"systemctl reset-failed drill-cut 2>/dev/null; systemd-run --unit=drill-cut --setenv=HOME=/root "
                f"--working-directory=/opt/shopping-agent {PYTHON} cut {args.what} {args.mode}"
            )
        log("asked for it")
        down, up, seen = watch(client)
    log(f"back after {up - down:.0f} s")

    wait_for(
        "SSM",
        lambda: aws(
            "ssm",
            "describe-instance-information",
            "--filters",
            f"Key=InstanceIds,Values={server.id}",
            "--query",
            "InstanceInformationList[?PingStatus=='Online']",
        ),
        300,
        3,
    )
    state = server.run(AFTER)
    if args.how == "reboot":
        result: dict[str, Any] = {"started": started, "what": "reboot"}
        gone = float(server.run("cat /var/lib/shopping-agent/reboot_at"))
    else:
        cut = server.run(
            "grep -h '\"cut\"' /var/lib/shopping-agent/drill.jsonl | tail -1"
        )
        gone = json.loads(cut)["cut"]
        result = json.loads(
            server.run(
                f"{ON_SERVER}{PYTHON} count {'--republish' if args.republish else ''} --out /tmp/drill-count.json >&2; "
                "cat /tmp/drill-count.json",
                2400,
            )
        )
    result["server_down"] = {
        "server_clock_ahead_seconds": ahead,
        "seconds_from_going_down_to_healthz_200": round(up + ahead - gone, 1),
        "seconds_healthz_failed": round(up - down, 1),
        "answers_meanwhile": seen,
        "boot_seconds_after_going_down": round(float(state.split()[1]) - gone, 1),
        "containers": {
            n: {"running": r == "true", "started": s, "restarts": int(c)}
            for _, n, r, s, c in (
                line.split()
                for line in state.splitlines()
                if line.startswith("container")
            )
        },
    }
    save(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

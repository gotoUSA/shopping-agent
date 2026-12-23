"""Tell Slack when the server is broken, and when it is fine again (003).

EventBridge Scheduler calls ``handler`` once a minute, from outside the server. It reads
/healthz and /status.json (what deploy/server/check.sh saw), and remembers in one
parameter how often in a row it saw what. Only the standard library, and the boto3 that
Lambda has. The log says what was seen and sent, never the Slack address.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple

# D4. With these, the slowest case is 295 s; seeing it three times would be over 5 minutes.
SEEN_IN_A_ROW = 2
STALE_AFTER = timedelta(seconds=120)
# Longer than the demo page's own 5 s wait for the agent. Together under the
# function's timeout (alert.tf), so that what was sent is still written down.
READ_TIMEOUT_SECONDS = 10
SLACK_TIMEOUT_SECONDS = 10

KOREA = timezone(timedelta(hours=9))
NO_ANSWER = "서버가 답하지 않음(꺼짐 또는 네트워크)"
CHECK_STOPPED = "서버 안 점검이 멈춤"
CHECK_UNREADABLE = "서버 안 점검 결과를 읽을 수 없음"
MEANING = {
    "web": "데모 화면",
    "agent": "상담 에이전트",
    "shop": "쇼핑몰",
    "disk": "디스크에 쓸 수 없음",
    "db": "PostgreSQL",
    "redis": "Redis",
    "worker": "주문 처리 워커",
    "worker_external": "외부 호출 워커",
}


class Answer(NamedTuple):
    code: int
    body: str


class Seen(NamedTuple):
    problems: list[str]
    at_once: bool = False  # do not wait to see it a second time


# --- what is wrong ---------------------------------------------------------------


def as_dict(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def broken_by_healthz(answer: Answer | None) -> list[str]:
    if answer is not None and answer.code == 200:
        return []
    said = as_dict(answer.body) if answer else {}
    if said.get("agent") == "unavailable":
        return ["agent"]  # it is the one that asks the shop, so nothing is known about that
    if said.get("shop") == "unavailable":
        return ["shop"]
    return ["web"]  # no answer, or Caddy's own error page


def broken_by_status(answer: Answer | None, now: datetime) -> Seen:
    said = as_dict(answer.body) if answer and answer.code == 200 else {}
    checks = said.get("checks")
    try:
        age = now - datetime.fromisoformat(said["checked_at"])
    except (KeyError, TypeError, ValueError):
        return Seen([CHECK_UNREADABLE])
    if not isinstance(checks, dict) or not checks:
        return Seen([CHECK_UNREADABLE])
    if age > STALE_AFTER:
        return Seen([CHECK_STOPPED], at_once=True)  # its old results say nothing about now
    return Seen([name for name, result in checks.items() if result != "ok"])


def look(healthz: Answer | None, status: Answer | None, now: datetime) -> Seen:
    if healthz is None and status is None:
        return Seen([NO_ANSWER])
    inside = broken_by_status(status, now)
    return Seen(broken_by_healthz(healthz) + inside.problems, inside.at_once)


# --- whether to say so -----------------------------------------------------------

# The state: {} while all is well, otherwise
#   since     when the trouble was first seen
#   seen      how often in a row
#   due       what Slack is to be told and has not taken yet
#   told      what Slack was told, once it was
#   fine      how often in a row all was well after that
#   fine_at   when that began


def decide(state: dict[str, Any], seen: Seen, now: datetime) -> tuple[dict[str, Any], str | None]:
    """The new state, and which message is due: "broken", "fixed" or none.

    The state still says that the message is due. Only ``after_sending`` changes that, so
    if Slack does not take it, the next run tries again (D5), also when all is well by then.
    """
    if "told" in state and state.get("fine", 0) >= SEEN_IN_A_ROW:
        return state, "fixed"  # Slack has not taken it yet; a new failure counts from the next run
    if seen.problems:
        state = {k: v for k, v in state.items() if k not in ("fine", "fine_at")}
        state = {"since": now.isoformat(), **state, "seen": state.get("seen", 0) + 1}
        if "told" not in state and (seen.at_once or state["seen"] >= SEEN_IN_A_ROW):
            due = state.get("due", [])  # with what Slack has not taken yet
            state["due"] = due + [p for p in seen.problems if p not in due]
        state["seen"] = min(state["seen"], SEEN_IN_A_ROW)
        return state, "broken" if "due" in state else None
    if "told" not in state and "due" not in state:
        return {}, None
    state = {"fine_at": now.isoformat(), **state, "fine": state.get("fine", 0) + 1}
    if "due" in state:
        return state, "broken"
    return state, "fixed" if state["fine"] >= SEEN_IN_A_ROW else None


def after_sending(state: dict[str, Any], message: str) -> dict[str, Any]:
    if message == "fixed":
        return {}
    return {**{k: v for k, v in state.items() if k != "due"}, "told": state["due"]}


def named(problems: list[str]) -> str:
    return ", ".join(f"{p} ({MEANING[p]})" if p in MEANING else p for p in problems)


def korean_time(moment: str) -> str:
    return datetime.fromisoformat(moment).astimezone(KOREA).strftime("%Y-%m-%d %H:%M:%S")


def text(message: str, state: dict[str, Any], site: str) -> str:
    first_seen = f"처음 본 시각: {korean_time(state['since'])} (한국 시각)"
    if message == "broken":
        return "\n".join([
            f"[고장] {named(state['due'])}",
            first_seen,
            f"서버: https://{site}",
            f"지금 상태: https://{site}/healthz , https://{site}/status.json",
        ])  # fmt: skip
    lasted = datetime.fromisoformat(state["fine_at"]) - datetime.fromisoformat(state["since"])
    minutes, seconds = divmod(round(lasted.total_seconds()), 60)
    return "\n".join([
        f"[복구] {named(state['told'])}",
        first_seen,
        f"이어진 시간: {minutes}분 {seconds}초",
        f"서버: https://{site}",
    ])  # fmt: skip


# --- the outside world -------------------------------------------------------------


def log(**what: Any) -> None:
    print(json.dumps(what, ensure_ascii=False))


def read(url: str) -> Answer | None:
    try:
        try:
            answer = urllib.request.urlopen(url, timeout=READ_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as exc:
            answer = exc  # has a body too, and reading that can fail as well
        with answer as r:
            return Answer(r.status, r.read().decode("utf-8", "replace"))
    except Exception as exc:  # any way of not answering is a result here
        log(no_answer=url, why=f"{type(exc).__name__}: {exc}"[:200])
        return None


def send(webhook: str, message: str) -> bool:
    request = urllib.request.Request(
        webhook,
        json.dumps({"text": message}).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=SLACK_TIMEOUT_SECONDS) as r:
            return r.status == 200
    except Exception as exc:  # the type only: a text could have the address in it
        log(slack_failed=type(exc).__name__, code=getattr(exc, "code", None))
        return False


def run(ssm: Any, site: str, state_name: str, webhook_name: str, now: datetime) -> None:
    urls = [f"https://{site}/healthz", f"https://{site}/status.json"]
    with ThreadPoolExecutor(len(urls)) as pool:
        healthz, status = pool.map(read, urls)
    seen = look(healthz, status, now)
    log(seen=seen.problems)

    old = as_dict(ssm.get_parameter(Name=state_name)["Parameter"]["Value"])
    state, message = decide(old, seen, now)
    if message:
        webhook = ssm.get_parameter(Name=webhook_name, WithDecryption=True)["Parameter"]["Value"]
        if send(webhook, text(message, state, site)):
            log(sent=message, problems=state["due" if message == "broken" else "told"], since=state["since"],
                at=datetime.now(timezone.utc).isoformat(timespec="seconds"))  # fmt: skip
            state = after_sending(state, message)
    if state != old:
        ssm.put_parameter(Name=state_name, Value=json.dumps(state, ensure_ascii=False), Overwrite=True)


def handler(event: Any, context: Any) -> None:
    import boto3  # in Lambda, not in this repository's own environment

    run(boto3.client("ssm"), os.environ["SITE_ADDRESS"], os.environ["STATE_PARAMETER"],
        os.environ["WEBHOOK_PARAMETER"], datetime.now(timezone.utc))  # fmt: skip

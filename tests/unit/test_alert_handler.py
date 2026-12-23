"""infra/alert/handler.py: when Slack is told that the server is broken (003 D4, D5, D6).

Parameter Store, Slack and the server are fakes. Not the real Lambda: the seven failures
on the real server are in docs/drills/SERVER.md.
"""

from __future__ import annotations

import email.message
import importlib.util
import io
import json
import re
import threading
import urllib.error
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

from tests.helpers import demo_web_health

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("alert_handler", ROOT / "infra" / "alert" / "handler.py")
handler = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(handler)

Answer, Seen = handler.Answer, handler.Seen
NOW = datetime(2026, 12, 23, 1, 0, 0, tzinfo=timezone.utc)
ALL_OK = dict.fromkeys(("disk", "db", "redis", "worker", "worker_external"), "ok")
HEALTHY = Answer(200, '{"status": "ok"}')


def status(age: float = 0, now: datetime = NOW, **checks: str) -> Answer:
    checked_at = (now - timedelta(seconds=age)).isoformat()
    return Answer(200, json.dumps({"checked_at": checked_at, "checks": {**ALL_OK, **checks}}))


# --- what is wrong ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent_answer", "problems"),
    [
        (httpx.Response(200, json={"status": "ok", "version": "v", "shop": "ok"}), []),
        (httpx.Response(503, json={"status": "unavailable", "version": "v", "shop": "unavailable"}), ["shop"]),
        (httpx.ConnectError("refused"), ["agent"]),
    ],
)
async def test_look_names_what_the_demo_pages_own_healthz_says_is_down(monkeypatch, agent_answer, problems):
    page, _ = await demo_web_health(monkeypatch, "v", agent_answer)
    assert handler.look(Answer(page.status_code, page.text), status(), NOW) == Seen(problems)


@pytest.mark.parametrize(
    ("healthz", "inside", "problems"),
    [
        (None, None, [handler.NO_ANSWER]),
        (None, status(), ["web"]),
        (Answer(502, ""), status(), ["web"]),  # Caddy, without the demo page behind it
        (Answer(503, "[]"), status(), ["web"]),
        (HEALTHY, None, [handler.CHECK_UNREADABLE]),
        (HEALTHY, status(disk="fail"), ["disk"]),  # E8: /healthz stays 200 with a full disk
        (Answer(502, ""), status(redis="fail", worker="fail"), ["web", "redis", "worker"]),
    ],
)
def test_look_puts_both_answers_together(healthz, inside, problems):
    assert handler.look(healthz, inside, NOW) == Seen(problems)


@pytest.mark.parametrize(
    "answer",
    [
        Answer(404, status().body),
        Answer(200, "<html>"),
        Answer(200, "[]"),
        Answer(200, json.dumps({"checks": ALL_OK})),
        Answer(200, json.dumps({"checked_at": None, "checks": ALL_OK})),
        Answer(200, json.dumps({"checked_at": "soon", "checks": ALL_OK})),
        Answer(200, json.dumps({"checked_at": "2026-12-23T01:00:00", "checks": ALL_OK})),  # no zone
        Answer(200, json.dumps({"checked_at": NOW.isoformat()})),
        Answer(200, json.dumps({"checked_at": NOW.isoformat(), "checks": {}})),
        Answer(200, json.dumps({"checked_at": NOW.isoformat(), "checks": "ok"})),
    ],
)
def test_status_that_cannot_be_read_is_a_problem_and_not_all_well(answer):
    assert handler.broken_by_status(answer, NOW) == Seen([handler.CHECK_UNREADABLE])


def test_status_older_than_120_seconds_is_told_at_once_without_its_old_results():
    assert handler.broken_by_status(status(120, db="fail"), NOW) == Seen(["db"], at_once=False)
    assert handler.broken_by_status(status(121, db="fail"), NOW) == Seen([handler.CHECK_STOPPED], at_once=True)


# --- run after run ------------------------------------------------------------------

SITE = "shop.example"
STATE, WEBHOOK = "/alert/state", "/alert/slack_webhook"
SECRET = "T000/B000/s3cretpart"
ADDRESS = f"https://hooks.slack.com/services/{SECRET}"


class FakeParameterStore:
    """The two calls that ``run`` makes, with boto3's argument names."""

    def __init__(self):
        self.values = {STATE: "{}", WEBHOOK: ADDRESS}
        self.writes = 0
        self.refuses_writes = False

    def get_parameter(self, *, Name, WithDecryption=False):
        assert WithDecryption or Name != WEBHOOK  # it would be the encrypted text
        return {"Parameter": {"Value": self.values[Name]}}

    def put_parameter(self, *, Name, Value, Overwrite):
        if self.refuses_writes:
            raise RuntimeError("ThrottlingException")
        assert (Name, Overwrite) == (STATE, True)
        self.values[Name] = Value
        self.writes += 1


class World:
    """The server, Slack and Parameter Store, looked at once a minute."""

    def __init__(self):
        self.ssm = FakeParameterStore()
        self.now = NOW
        self.slack = 200
        self.tried: list[str] = []  # what was sent to Slack, taken or not
        self.told: list[str] = []  # what Slack took

    def urlopen(self, target, timeout):
        if isinstance(target, str):
            answer = {f"https://{SITE}/healthz": HEALTHY, f"https://{SITE}/status.json": self.status}[target]
            if answer is None:
                raise urllib.error.URLError("timed out")
            return FakeResponse(answer)
        assert target.full_url == ADDRESS
        message = json.loads(target.data)["text"]
        self.tried.append(message)
        if isinstance(self.slack, Exception):
            raise self.slack
        if self.slack == 200:
            self.told.append(message)
        return FakeResponse(Answer(self.slack, "ok"))

    def minute(self, age: float = 0, **checks: str) -> int:
        """One run; how many messages Slack took in it."""
        before = len(self.told)
        self.status = status(age, self.now, **checks)
        try:
            handler.run(self.ssm, SITE, STATE, WEBHOOK, self.now)
        finally:
            self.now += timedelta(minutes=1)
        return len(self.told) - before


class FakeResponse(io.BytesIO):
    def __init__(self, answer):
        super().__init__(answer.body.encode())
        self.status = answer.code


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(handler.urllib.request, "urlopen", w.urlopen)
    return w


FAIL = {"db": "fail"}


def test_failure_is_told_once_and_its_end_once(world):
    sent = [world.minute(**checks) for checks in (FAIL, FAIL, FAIL, FAIL, {}, {}, {}, {})]
    assert sent == [0, 1, 0, 0, 0, 1, 0, 0]
    assert world.told == [
        "[고장] db (PostgreSQL)\n"
        "처음 본 시각: 2026-12-23 10:00:00 (한국 시각)\n"
        f"서버: https://{SITE}\n"
        f"지금 상태: https://{SITE}/healthz , https://{SITE}/status.json",
        "[복구] db (PostgreSQL)\n"
        "처음 본 시각: 2026-12-23 10:00:00 (한국 시각)\n"
        "이어진 시간: 4분 0초\n"
        f"서버: https://{SITE}",
    ]
    assert json.loads(world.ssm.values[STATE]) == {}


def test_failure_seen_only_once_is_never_told_however_often(world):
    assert [world.minute(**checks) for checks in (FAIL, {}, FAIL, {}, {})] == [0] * 5
    assert world.tried == []


def test_one_good_look_in_the_middle_is_neither_an_end_nor_a_new_failure(world):
    sent = [world.minute(**checks) for checks in (FAIL, FAIL, {}, FAIL, FAIL, {}, {})]
    assert sent == [0, 1, 0, 0, 0, 0, 1]
    assert "이어진 시간: 5분 0초" in world.told[-1]  # from the first failure to the last good stretch


def test_second_failure_after_the_end_of_the_first_is_told_again(world):
    sent = [world.minute(**checks) for checks in (FAIL, FAIL, {}, {}, {"disk": "fail"}, {"disk": "fail"})]
    assert sent == [0, 1, 0, 1, 0, 1]
    assert world.told[-1].startswith("[고장] disk (디스크에 쓸 수 없음)\n처음 본 시각: 2026-12-23 10:04:00")


def test_check_that_stopped_is_told_at_the_first_look(world):
    assert [world.minute(age=120), world.minute(age=121), world.minute(age=181)] == [0, 1, 0]
    assert world.told[0].startswith(f"[고장] {handler.CHECK_STOPPED}\n")


@pytest.mark.parametrize("refusal", [500, urllib.error.URLError("timed out")])
def test_message_that_slack_did_not_take_is_sent_again_until_it_does(world, refusal):
    world.minute(**FAIL)
    world.slack = refusal
    assert [world.minute(**FAIL), world.minute(**FAIL)] == [0, 0]
    world.slack = 200
    assert [world.minute(**FAIL), world.minute(**FAIL)] == [1, 0]
    world.slack = refusal
    assert [world.minute(), world.minute(), world.minute()] == [0, 0, 0]
    world.slack = 200
    assert [world.minute(), world.minute()] == [1, 0]
    assert [m[:4] for m in world.told] == ["[고장]", "[복구]"]
    assert "이어진 시간: 5분 0초" in world.told[1]  # until it was fine, not until Slack was
    assert len(world.tried) == 6


@pytest.mark.parametrize("fine_before_slack_is_back", [1, 3])
def test_message_that_slack_did_not_take_still_comes_when_the_failure_is_over(world, fine_before_slack_is_back):
    world.minute(**FAIL)
    world.slack = 500
    world.minute(**FAIL)
    for _ in range(fine_before_slack_is_back - 1):
        world.minute()
    world.slack = 200
    assert [world.minute(), world.minute(), world.minute()] == [1, 1, 0]
    assert world.told[0].startswith("[고장] db (PostgreSQL)\n처음 본 시각: 2026-12-23 10:00:00")
    assert world.told[1].startswith("[복구] db (PostgreSQL)\n")
    assert "이어진 시간: 2분 0초" in world.told[1]
    assert json.loads(world.ssm.values[STATE]) == {}


def test_failure_that_slack_did_not_take_is_still_named_after_another_one(world):
    world.slack = 500
    for checks in ({"redis": "fail"}, {"redis": "fail"}, {}, {}, FAIL):
        world.minute(**checks)
    world.slack = 200
    assert [world.minute(**FAIL), world.minute(), world.minute()] == [1, 0, 1]
    assert world.told[0].startswith("[고장] redis (Redis), db (PostgreSQL)\n처음 본 시각: 2026-12-23 10:00:00")


def test_end_that_slack_did_not_take_still_comes_and_then_the_next_failure(world):
    for checks in ({"redis": "fail"}, {"redis": "fail"}, {}):
        world.minute(**checks)
    world.slack = 500
    world.minute()
    world.slack = 200
    assert [world.minute(**FAIL) for _ in range(4)] == [1, 0, 1, 0]
    assert [m.split("\n")[0] for m in world.told] == ["[고장] redis (Redis)", "[복구] redis (Redis)", "[고장] db (PostgreSQL)"]
    assert "이어진 시간: 2분 0초" in world.told[1]


def test_state_that_cannot_be_saved_ends_in_an_error_and_the_message_comes_again(world):
    world.minute(**FAIL)
    world.ssm.refuses_writes = True
    with pytest.raises(RuntimeError):
        world.minute(**FAIL)
    world.ssm.refuses_writes = False
    assert [world.minute(**FAIL), world.minute(**FAIL)] == [1, 0]
    assert len(world.told) == 2


def test_state_is_written_only_when_it_changes(world):
    for _ in range(3):
        world.minute()
    assert world.ssm.writes == 0
    for _ in range(5):
        world.minute(**FAIL)
    assert world.ssm.writes == 2  # seen once; seen twice and told


# --- the outside world ----------------------------------------------------------------


def test_slack_address_is_never_in_the_log(world, capsys):
    refused = urllib.error.HTTPError(ADDRESS, 403, f"no {ADDRESS}", email.message.Message(), io.BytesIO())
    for failure in (refused, ValueError(f"unknown url: {ADDRESS}")):
        world.slack = failure
        world.minute(**FAIL)
        world.minute(**FAIL)
    world.slack = 200
    world.minute(**FAIL)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {"slack_failed": "HTTPError", "code": 403} in lines
    assert {"slack_failed": "ValueError", "code": None} in lines
    [sent] = [line for line in lines if "sent" in line]
    assert (sent["sent"], sent["problems"]) == ("broken", ["db"])
    assert SECRET not in json.dumps(lines)


@pytest.fixture
def server():
    """A real HTTP server on this PC: answers with ``code``, keeps what was posted."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(self.server.code)
            if self.server.promised:
                self.send_header("Content-Length", str(self.server.promised))
            self.end_headers()
            self.wfile.write("본문".encode())

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.posted.append((self.headers["Content-Type"], json.loads(body)))
            self.do_GET()

        def log_message(self, *args):
            pass

    http = HTTPServer(("127.0.0.1", 0), Handler)
    http.code, http.posted, http.promised = 200, [], None
    http.url = f"http://127.0.0.1:{http.server_port}/"
    thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    yield http
    http.shutdown()
    thread.join()
    http.server_close()


@pytest.mark.parametrize("code", [200, 404, 503])
def test_read_gives_the_body_of_an_error_answer_too(server, code):
    server.code = code
    assert handler.read(server.url) == Answer(code, "본문")


@pytest.mark.parametrize("code", [200, 502])
def test_read_gives_none_when_the_answer_breaks_off(server, code):
    server.code, server.promised = code, 100  # more bytes than come
    assert handler.read(server.url) is None


def test_read_gives_none_when_nothing_answers(monkeypatch):
    def refuse(url, timeout):
        assert timeout == handler.READ_TIMEOUT_SECONDS
        raise ConnectionRefusedError

    monkeypatch.setattr(handler.urllib.request, "urlopen", refuse)
    assert handler.read("https://shop.example/healthz") is None


@pytest.mark.parametrize(("code", "taken"), [(200, True), (204, False), (404, False), (500, False)])
def test_send_posts_json_and_only_a_200_counts_as_taken(server, code, taken):
    server.code = code
    assert handler.send(server.url, "[고장] db") is taken
    assert server.posted == [("application/json", {"text": "[고장] db"})]


# --- the same names and numbers in the other files -----------------------------------------


def test_every_check_of_the_server_has_a_meaning_in_the_message():
    checks = re.search(r"^CHECKS=\((.+)\)$", (ROOT / "deploy/server/check.sh").read_text("utf-8"), re.M)[1].split()
    assert set(handler.MEANING) == {"web", "agent", "shop", *checks}
    assert set(checks) == set(ALL_OK)


def test_function_has_time_to_write_down_what_it_sent_and_is_not_run_twice():
    terraform = (ROOT / "infra/alert.tf").read_text("utf-8")
    timeout = int(re.search(r"^\s*timeout\s*=\s*(\d+)", terraform, re.M)[1])
    assert timeout >= handler.READ_TIMEOUT_SECONDS + handler.SLACK_TIMEOUT_SECONDS + 10
    # D5: the function's own retries, and the schedule's
    assert re.findall(r"maximum_retry_attempts\s*=\s*(\d+)", terraform) == ["0", "0"]

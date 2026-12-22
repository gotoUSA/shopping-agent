"""The outside world for the drills: an external API and a Toss stand-in (002 D11).

    python mock_server.py [port]

- ``POST /control`` sets the mode, e.g. ``{"external": "down"}`` or
  ``{"toss": "ok", "toss_delay": 25}``. ``GET /control`` returns it.
- External API: ``POST /external/jobs/{id}``. When it is ``down`` the connection is
  closed without an answer, as if the server had died. ``GET /external/jobs`` returns
  what arrived: how often each job was accepted, and every sender's attempts.
- Toss: ``POST /v1/payments/confirm`` and ``GET /v1/payments/{key}``, the two calls
  the shop makes for a confirmation. ``toss`` is ``ok``, ``reject`` (card refused, 400)
  or ``error`` (500), after ``toss_delay`` seconds. A payment counts as approved even
  if the shop stopped waiting, and asking again for an approved one is refused as already
  processed. ``GET /toss/calls`` and ``GET /toss/payments`` return the calls and the
  approved payments. For drill B6.

It replays shapes only: what runs against it says nothing about the real Toss.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_PORT = 8400
TOSS_ERRORS = {
    "reject": (400, {"code": "REJECT_CARD_PAYMENT", "message": "한도초과 혹은 잔액부족으로 결제에 실패했습니다."}),
    "error": (500, {"code": "FAILED_INTERNAL_SYSTEM_PROCESSING", "message": "내부 시스템 처리 작업이 실패했습니다."}),
}

lock = threading.Lock()
mode: dict[str, Any] = {"external": "up", "toss": "ok", "toss_delay": 0.0}
accepted: Counter[str] = Counter()
attempts: list[dict[str, Any]] = []
payments: dict[str, dict[str, Any]] = {}
toss_calls: list[dict[str, Any]] = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def body(self) -> dict[str, Any]:
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")

    def answer(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path == "/control":
            self.answer(200, mode)
        elif self.path == "/external/jobs":
            with lock:
                self.answer(200, {"accepted": dict(accepted), "attempts": list(attempts)})
        elif self.path == "/toss/calls":
            with lock:
                self.answer(200, list(toss_calls))
        elif self.path == "/toss/payments":
            with lock:
                self.answer(200, dict(payments))
        elif self.path.startswith("/v1/payments/"):
            payment = payments.get(self.path.rsplit("/", 1)[-1])
            missing = {"code": "NOT_FOUND_PAYMENT", "message": "존재하지 않는 결제 정보 입니다."}
            self.answer(200 if payment else 404, payment or missing)
        else:
            self.answer(404, {"error": "no such path"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        body = self.body()
        if self.path == "/control":
            with lock:
                mode.update(body)
            self.answer(200, mode)
        elif self.path.startswith("/external/jobs/"):
            self.external(self.path.rsplit("/", 1)[-1])
        elif self.path == "/v1/payments/confirm":
            self.confirm(body)
        else:
            self.answer(404, {"error": "no such path"})

    def external(self, job_id: str) -> None:
        with lock:
            up = mode["external"] == "up"
            if up:
                accepted[job_id] += 1
            attempts.append(
                {"at": time.time(), "job": job_id, "sender": self.headers.get("X-Sender", ""), "up": up}
            )
        if up:
            self.answer(200, {"job": job_id})
        else:
            self.close_connection = True

    def confirm(self, body: dict[str, Any]) -> None:
        with lock:
            how, delay = mode["toss"], float(mode["toss_delay"])
            toss_calls.append({"at": time.time(), "order": body.get("orderId"), "mode": how, "delay": delay})
        time.sleep(delay)
        if how in TOSS_ERRORS:
            self.answer(*TOSS_ERRORS[how])
            return
        payment = {
            "paymentKey": body["paymentKey"],
            "orderId": body["orderId"],
            "totalAmount": body["amount"],
            "status": "DONE",
            "method": "카드",
            "approvedAt": datetime.now(timezone.utc).isoformat(),
        }
        with lock:
            repeated = payments.setdefault(body["paymentKey"], payment) is not payment
        if repeated:
            self.answer(400, {"code": "ALREADY_PROCESSED_PAYMENT", "message": "이미 처리된 결제 입니다."})
        else:
            self.answer(200, payment)

    def log_message(self, *args: Any) -> None:
        return None


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()

"""A local HTTP server that answers google-genai's generateContent like Gemini.

The real google-genai client and Baldur's ``wrap`` talk to it through
``HttpOptions(base_url=...)``, so the outage path runs through the same SDK
error classes and Baldur classification as production. It replays the response
shapes only: tests on it are fake runs, not runs against the real Gemini
(``process.md`` 4).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DAILY_QUOTA = (
    429,
    {
        "error": {
            "code": 429,
            "message": "You exceeded your current quota.",
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
                }
            ],
        }
    },
)


# The real Gemini sends token counts with every answer. The prompt count
# includes the cached tokens; the total is prompt + candidates + thoughts.
USAGE = {
    "promptTokenCount": 1094,
    "cachedContentTokenCount": 1000,
    "candidatesTokenCount": 19,
    "thoughtsTokenCount": 51,
    "totalTokenCount": 1164,
}


def text_reply(text: str) -> tuple[int, dict[str, Any]]:
    return 200, {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": USAGE,
    }


def call_reply(name: str, args: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    return 200, {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"functionCall": {"name": name, "args": args or {}}}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": USAGE,
    }


class FakeGemini:
    def __init__(self) -> None:
        # Responses by model name; a model with an empty queue answers with its default.
        self.queues: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        self.defaults: dict[str, tuple[int, dict[str, Any]]] = {}
        # Models that take the request and never answer, until the server closes.
        self.silent: set[str] = set()
        # Models that answer 200 and then never send the body, until the server closes.
        self.stalled: set[str] = set()
        self.closing = threading.Event()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.lock = threading.Lock()
        self.url = ""

    def next_response(self, model: str) -> tuple[int, dict[str, Any]]:
        with self.lock:
            queue = self.queues.get(model) or []
            if queue:
                return queue.pop(0)
            return self.defaults.get(model, DAILY_QUOTA)

    @contextmanager
    def serve(self, host: str = "127.0.0.1", port: int = 0) -> Iterator["FakeGemini"]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                model = self.path.split("/models/")[-1].split(":")[0]
                with fake.lock:
                    fake.requests.append((model, body))
                if model in fake.silent:
                    fake.closing.wait()
                    return
                if model in fake.stalled:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    fake.closing.wait()
                    return
                status, payload = fake.next_response(model)
                if status == 200:  # Gemini names the model that answered
                    payload = {"modelVersion": model, **payload}
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                return None

        server = ThreadingHTTPServer((host, port), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.url = f"http://{host}:{server.server_address[1]}"
        try:
            yield self
        finally:
            self.closing.set()
            server.shutdown()
            server.server_close()

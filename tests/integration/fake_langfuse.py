"""A local HTTP server that takes what the Langfuse SDK sends (004).

The real SDK sends to it, so the tests see the bytes that would leave this
server, not what the code meant to send. It only takes records: whether the real
Langfuse shows them as expected is not checked here (``process.md`` 4).
"""

from __future__ import annotations

import gzip
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)


def _value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    if kind == "array_value":
        return [_value(v) for v in value.array_value.values]
    if kind == "kvlist_value":
        return _attributes(value.kvlist_value.values)
    return getattr(value, kind) if kind else None


def _attributes(pairs: Any) -> dict[str, Any]:
    return {pair.key: _value(pair.value) for pair in pairs}


@dataclass(frozen=True)
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: str
    start: int
    end: int
    attributes: dict[str, Any]
    events: list[str]
    status_text: str

    def field(self, name: str) -> Any:
        """A Langfuse field of this observation, e.g. ``level``; None when it was not sent."""
        return self.attributes.get(f"langfuse.observation.{name}")

    @property
    def seconds(self) -> float:
        return (self.end - self.start) / 1e9


class FakeLangfuse:
    def __init__(self, answers: bool = True) -> None:
        self.answers = answers
        self.url = ""
        # Everything received: request lines, headers and decompressed bodies.
        self.received = b""
        self.spans: list[Span] = []  # in the order they ended
        self.outer_attributes: list[dict[str, Any]] = []  # of each resource and scope
        self.got_request = threading.Event()
        self._closing = threading.Event()
        self._lock = threading.Lock()

    def named(self, name: str) -> list[Span]:
        return [span for span in self.spans if span.name == name]

    def children(self, parent: Span) -> list[Span]:
        return [span for span in self.spans if span.parent_id == parent.span_id]

    def finds(self, text: str) -> bool:
        """Whether ``text`` was received in any form the SDK could write it in:
        as it is, JSON-escaped, or as a number in an attribute."""
        forms = {text.encode(), json.dumps(text)[1:-1].encode()}
        values = [str(v) for span in self.spans for v in span.attributes.values()]
        return any(form in self.received for form in forms) or any(text in v for v in values)

    def _take(self, head: str, body: bytes) -> None:
        with self._lock:
            self.received += head.encode() + body
            request = ExportTraceServiceRequest.FromString(body)
            for resource in request.resource_spans:
                self.outer_attributes.append(_attributes(resource.resource.attributes))
                for scope in resource.scope_spans:
                    self.outer_attributes.append(_attributes(scope.scope.attributes))
                    for s in scope.spans:
                        self.spans.append(
                            Span(
                                name=s.name,
                                trace_id=s.trace_id.hex(),
                                span_id=s.span_id.hex(),
                                parent_id=s.parent_span_id.hex(),
                                start=s.start_time_unix_nano,
                                end=s.end_time_unix_nano,
                                attributes=_attributes(s.attributes),
                                events=[e.name for e in s.events],
                                status_text=s.status.message,
                            )
                        )

    @contextmanager
    def serve(self) -> Iterator[FakeLangfuse]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                fake.got_request.set()
                if not fake.answers:
                    fake._closing.wait()
                    return
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                fake._take(f"{self.requestline}\n{self.headers}", body)
                answer = ExportTraceServiceResponse().SerializeToString()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args: Any) -> None:
                return None

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            yield self
        finally:
            self._closing.set()
            server.shutdown()
            server.server_close()

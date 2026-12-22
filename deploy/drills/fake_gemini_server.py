"""Runs in a container next to the agent (agent_memory.py): the integration tests' fake Gemini.

It asks for the order list, then answers, in turn; right only for one chat at a time.
How many calls arrived is kept in CALLS_FILE. Inside the network on purpose: a fake on
the PC, reached through Docker Desktop, now and then never got a request (002 B5).
"""

import itertools
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, "/fake")
from fake_gemini import FakeGemini, call_reply, text_reply  # noqa: E402

PORT = 8600
CALLS_FILE = Path("/tmp/calls")


class OrderListGemini(FakeGemini):
    def __init__(self) -> None:
        super().__init__()
        self.turn = itertools.cycle([call_reply("list_orders"), text_reply("주문 목록입니다.")])
        self.calls = 0

    def next_response(self, model: str) -> tuple[int, dict[str, Any]]:
        self.calls += 1
        CALLS_FILE.write_text(str(self.calls))
        self.requests.clear()  # the test server keeps every request; not needed here
        return next(self.turn)


if __name__ == "__main__":
    CALLS_FILE.write_text("0")
    with OrderListGemini().serve("0.0.0.0", PORT):
        print("fake Gemini ready", flush=True)
        while True:
            time.sleep(3600)

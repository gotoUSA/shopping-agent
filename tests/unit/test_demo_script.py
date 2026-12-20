"""The demo client's SSE parsing and account masking (scripts/demo.py, not server code)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "demo.py"
spec = importlib.util.spec_from_file_location("demo_script", SCRIPT)
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)


def test_parse_sse_groups_event_and_data_until_blank_line():
    lines = [
        "event: step",
        'data: {"tool": "get_order", "label": "주문 상세 조회 중", "thread_id": "t1"}',
        "",
        "event: done",
        'data: {"thread_id": "t1"}',
        "",
    ]
    assert list(demo.parse_sse(lines)) == [
        (
            "step",
            {"tool": "get_order", "label": "주문 상세 조회 중", "thread_id": "t1"},
        ),
        ("done", {"thread_id": "t1"}),
    ]


def test_parse_sse_keeps_a_last_event_without_trailing_blank_line():
    assert list(demo.parse_sse(["event: message", 'data: {"text": "안녕"}'])) == [
        ("message", {"text": "안녕"})
    ]


def test_mask_shows_only_last_four_digits():
    assert demo.mask("110987654321") == "********4321"
    assert demo.mask("123") == "123"

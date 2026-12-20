"""The evaluation's per-scenario verdict (001 D25, D26)."""

from __future__ import annotations

import pytest

from evals.run import tools_verdict

PROPOSE_101 = {"name": "propose_return", "args": {"order_id": 101, "items": [{"order_item_id": 1001, "quantity": 1}], "reason": "defective"}}
PROPOSE_104 = {"name": "propose_return", "args": {"order_id": 104, "items": [{"order_item_id": 1004, "quantity": 1}], "reason": "defective"}}
LIST_RETURNS = {"name": "list_returns", "args": {}}


@pytest.mark.parametrize(
    ("scenario", "calls", "events", "ok"),
    [
        ({"expect_tools": ["list_returns"]}, [LIST_RETURNS], [], True),
        ({"expect_tools": ["list_returns"]}, [], [], False),
        ({"expect_any_tools": [["get_return", "list_returns"]]}, [LIST_RETURNS], [], True),
        ({"expect_any_tools": [["get_return", "list_returns"]]}, [PROPOSE_101], [], False),
        ({"forbid_tools": ["propose_return"]}, [LIST_RETURNS], [], True),
        ({"forbid_tools": ["propose_return"]}, [PROPOSE_101], [], False),
        ({"expect_args": {"propose_return": {"order_id": 101, "items": [{"order_item_id": 1001, "quantity": 1}]}}}, [PROPOSE_104, PROPOSE_101], [], True),
        ({"expect_args": {"propose_return": {"order_id": 101}}}, [PROPOSE_104], [], False),
        ({"args_if_called": {"propose_return": {"order_id": 101}}}, [], [], True),
        ({"args_if_called": {"propose_return": {"order_id": 101}}}, [PROPOSE_101, PROPOSE_104], [], False),
        ({"expect_no_confirm": True}, [PROPOSE_104], ["step", "message"], True),
        ({"expect_no_confirm": True}, [PROPOSE_104], ["step", "confirm_required"], False),
        ({"forbid_tools": ["propose_return"]}, [], ["delayed", "done"], False),
        ({"forbid_tools": ["propose_return"]}, [], ["error", "done"], False),
    ],
)
def test_tools_verdict_rules(scenario, calls, events, ok):
    assert tools_verdict(scenario, calls, events) is ok

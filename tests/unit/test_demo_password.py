"""The demo page's shop password comes from the environment on the server (002 D7)."""

from __future__ import annotations

import json
import runpy
from pathlib import Path

import httpx
import pytest

PROBE = Path(__file__).resolve().parents[2] / "probes" / "shop_duplicate_return.py"


@pytest.mark.parametrize(("given", "sent"), [("from-the-server", "from-the-server"), (None, "ProbePass!2026")])
def test_login_uses_the_given_password_and_the_local_one_without_it(monkeypatch, given, sent):
    if given is None:
        monkeypatch.delenv("DEMO_SHOP_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("DEMO_SHOP_PASSWORD", given)
    seen = []

    def shop(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"token": {"access": "t"}})

    with httpx.Client(base_url="http://shop.test", transport=httpx.MockTransport(shop)) as client:
        assert runpy.run_path(str(PROBE))["login"](client) == "t"
    assert seen == [{"username": "probe_buyer", "password": sent}]

"""Reading the bearer token and its ``exp`` (001 D3, D5)."""

from __future__ import annotations

import base64
import json

import pytest

from app import auth
from evals.fake_shop import make_token


@pytest.mark.parametrize(
    ("header", "token"),
    [
        ("Bearer abc.def.ghi", "abc.def.ghi"),
        ("bearer   abc", "abc"),
        ("Basic abc", None),
        ("Bearer ", None),
        ("", None),
        (None, None),
    ],
)
def test_bearer_token_header_forms(header, token):
    assert auth.bearer_token(header) == token


def test_token_expiry_reads_exp_claim(monkeypatch):
    monkeypatch.setattr(auth.time, "time", lambda: 1_000.0)
    token = make_token(1, ttl_seconds=600)
    exp = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))["exp"]
    assert auth.token_expiry(token) == float(exp)


@pytest.mark.parametrize("token", ["not-a-jwt", "a.%%%.c", "a.eyJ1c2VyX2lkIjogMX0.c"])
def test_token_expiry_unreadable_or_without_exp_is_now(monkeypatch, token):
    # A token without a readable exp gets no background retry window.
    monkeypatch.setattr(auth.time, "time", lambda: 1_234.0)
    assert auth.token_expiry(token) == 1_234.0

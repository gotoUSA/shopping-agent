"""Reading the customer's shop token.

The agent does not verify the token itself (it does not hold the shop's signing
key, 001 D5): the shop answers ``GET /api/users/profile/`` only for a valid one.
The ``exp`` claim is read without verification, and only to know how long a
request waiting on Gemini may still be retried with this token (001 D3).
"""

from __future__ import annotations

import base64
import json
import time


def bearer_token(header: str | None) -> str | None:
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def token_expiry(token: str) -> float:
    """The token's ``exp`` as a Unix time; now if it cannot be read (no retry then)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return float(claims["exp"])
    except (IndexError, ValueError, KeyError, TypeError):
        return time.time()

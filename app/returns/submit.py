"""Send a confirmed return to the shop at most once per confirmation (001 D2, D11, D12, D16).

The refund account arrives with the customer's confirmation, goes into the one
``POST /api/returns/`` body and nowhere else: not the submission row, not the
graph, not a log line (001 D1).

States of a submission row:

- ``sending``: one request owns it and may be talking to the shop right now
- ``done`` / ``already`` / ``rejected``: final, answered from the row
- ``uncertain``: the shop may or may not have created the return (timeout,
  connection error, 5xx) and the reconcile could not tell
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from app.shop_client import ALREADY_PROCESSING_MESSAGE, ShopClient, ShopError
from app.store import Confirmation, Store, Submission

# 001 D16: one resend after a reconcile found no return, so at most two sends.
MAX_SENDS_PER_CONFIRMATION = 2
# A row still ``sending`` this many shop timeouts after it started belongs to a
# request that stopped (a send, a reconcile and a resend fit inside it): 001 D11.
STALE_SENDING_TIMEOUTS = 4
WAIT_POLL_SECONDS = 0.2

FINAL_STATUSES = ("done", "already", "rejected")


@dataclass(frozen=True)
class SubmitOutcome:
    """What the customer is told. ``kind`` is done, already, rejected, checking,
    auth or cancelled."""

    kind: str
    message: str
    return_number: str | None = None

    def as_resume_value(self) -> dict[str, Any]:
        """The value the graph resumes with: no account data in it (001 D1)."""
        return {
            "kind": self.kind,
            "message": self.message,
            "return_number": self.return_number,
        }


def outcome_done(return_number: str) -> SubmitOutcome:
    return SubmitOutcome(
        "done",
        f"반품 신청이 접수되었습니다. 반품 번호는 {return_number}입니다.",
        return_number,
    )


OUTCOME_ALREADY = SubmitOutcome(
    "already", "이 주문은 이미 반품이 접수되어 처리 중입니다."
)
OUTCOME_CHECKING = SubmitOutcome(
    "checking",
    "반품 신청 결과를 확인하고 있습니다. 잠시 뒤 같은 확인을 다시 보내 주시면 결과를 알려 드립니다.",
)
OUTCOME_AUTH = SubmitOutcome(
    "auth", "로그인이 만료되었습니다. 다시 로그인한 뒤 같은 확인을 다시 보내 주세요."
)
OUTCOME_CANCELLED = SubmitOutcome("cancelled", "반품 신청을 취소했습니다.")
OUTCOME_NOT_FOUND = SubmitOutcome(
    "rejected", "반품을 신청하지 못했습니다: 확인 요청을 찾을 수 없습니다."
)


def outcome_rejected(shop_message: str) -> SubmitOutcome:
    return SubmitOutcome("rejected", f"반품을 신청하지 못했습니다: {shop_message}")


def outcome_from_row(row: Submission) -> SubmitOutcome:
    if row.status == "done" and row.return_number:
        return outcome_done(row.return_number)
    if row.status == "already":
        return OUTCOME_ALREADY
    if row.status == "rejected":
        return outcome_rejected(row.message or "")
    return OUTCOME_CHECKING


class ReturnSubmitter:
    def __init__(
        self, store: Store, shop: ShopClient, shop_timeout_seconds: float
    ) -> None:
        self._store = store
        self._shop = shop
        self._wait_seconds = shop_timeout_seconds
        self._stale_seconds = shop_timeout_seconds * STALE_SENDING_TIMEOUTS

    async def submit(
        self,
        confirmation: Confirmation,
        account: dict[str, str],
        token: str,
        customer_id: int,
    ) -> SubmitOutcome:
        body = self._body(confirmation, account)
        cid = confirmation.confirmation_id
        if await self._store.claim_submission(cid, customer_id, confirmation.order_id):
            return await self._send(cid, confirmation.order_id, body, token)

        deadline = time.monotonic() + self._wait_seconds
        while True:
            row = await self._store.get_submission(cid, customer_id)
            if row is None:
                # The row was dropped after a 401 (nothing was created): start over.
                if await self._store.claim_submission(
                    cid, customer_id, confirmation.order_id
                ):
                    return await self._send(cid, confirmation.order_id, body, token)
                if await self._store.get_submission(cid, customer_id) is None:
                    # The row exists but belongs to another customer: never
                    # answer with, or wait on, someone else's submission.
                    return OUTCOME_NOT_FOUND
                continue
            if row.status in FINAL_STATUSES:
                return outcome_from_row(row)
            stale = (
                row.status == "sending"
                and time.time() - row.started_at >= self._stale_seconds
            )
            if row.status == "uncertain" or stale:
                if await self._store.take_over_submission(
                    cid, customer_id, row.updated_at
                ):
                    return await self._reconcile(
                        cid, confirmation.order_id, body, token
                    )
                continue
            # Another request owns the row: wait for its answer (001 D11).
            if time.monotonic() >= deadline:
                return OUTCOME_CHECKING
            await asyncio.sleep(WAIT_POLL_SECONDS)

    @staticmethod
    def _body(confirmation: Confirmation, account: dict[str, str]) -> dict[str, Any]:
        proposal = confirmation.proposal
        return {
            "order_id": confirmation.order_id,
            "type": "refund",
            "reason": proposal["reason"],
            # The shop rejects a blank reason_detail (measured 2026-12-20).
            "reason_detail": proposal.get("reason_detail")
            or proposal["reason_display"],
            "items": [
                {
                    "order_item_id": int(i["order_item_id"]),
                    "quantity": int(i["quantity"]),
                }
                for i in proposal["items"]
            ],
            "refund_account_bank": account["refund_account_bank"],
            "refund_account_number": account["refund_account_number"],
            "refund_account_holder": account["refund_account_holder"],
        }

    async def _send(
        self, cid: str, order_id: int, body: dict[str, Any], token: str
    ) -> SubmitOutcome:
        await self._store.count_send(cid)
        try:
            created = await self._shop.create_return(token, body)
        except ShopError as exc:
            if exc.kind == "rejected":
                if exc.message == ALREADY_PROCESSING_MESSAGE:
                    await self._store.finish_submission(cid, "already")
                    return OUTCOME_ALREADY
                await self._store.finish_submission(
                    cid, "rejected", message=exc.message
                )
                return outcome_rejected(exc.message)
            if exc.kind == "not_found":
                message = "주문을 찾을 수 없습니다."
                await self._store.finish_submission(cid, "rejected", message=message)
                return outcome_rejected(message)
            if exc.kind == "unauthorized":
                # The shop refused the token before doing anything, so this
                # send does not count. If an earlier send was uncertain, keep
                # that: the next try must look up before sending (001 D2).
                row = await self._store.get_submission_by_id(cid)
                if row is not None and row.sends > 1:
                    await self._store.uncount_send(cid)
                    await self._store.finish_submission(cid, "uncertain")
                else:
                    await self._store.delete_submission(cid)
                return OUTCOME_AUTH
            await self._store.finish_submission(cid, "uncertain")
            return await self._reconcile(cid, order_id, body, token)
        await self._store.finish_submission(
            cid,
            "done",
            return_id=created.return_id,
            return_number=created.return_number,
        )
        return outcome_done(created.return_number)

    async def _reconcile(
        self, cid: str, order_id: int, body: dict[str, Any], token: str
    ) -> SubmitOutcome:
        """Look for the order's open return before any resend (001 D2, D16)."""
        try:
            found = await self._shop.find_open_return(token, order_id)
        except ShopError:
            # Could not look: never resend blind (001 D2).
            await self._store.finish_submission(cid, "uncertain")
            return OUTCOME_CHECKING
        if found is not None:
            await self._store.finish_submission(
                cid,
                "done",
                return_id=found.return_id,
                return_number=found.return_number,
            )
            return outcome_done(found.return_number)
        row = await self._store.get_submission_by_id(cid)
        if row is not None and row.sends < MAX_SENDS_PER_CONFIRMATION:
            return await self._send(cid, order_id, body, token)
        await self._store.finish_submission(cid, "uncertain")
        return OUTCOME_CHECKING

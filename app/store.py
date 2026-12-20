"""The agent's own SQLite tables: thread owners, the messages a customer sees,
return confirmations and submissions, and requests waiting on Gemini.

Nothing here holds a refund account or a customer token (001 D1, D3). The
LangGraph checkpointer keeps the model's conversation in its own file.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    thread_id TEXT PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL REFERENCES threads(thread_id),
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    payload TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, id);
CREATE TABLE IF NOT EXISTS confirmations (
    confirmation_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    customer_id INTEGER NOT NULL,
    tool_call_id TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    proposal TEXT NOT NULL,
    created_at REAL NOT NULL,
    told_kind TEXT,
    UNIQUE (thread_id, tool_call_id)
);
CREATE TABLE IF NOT EXISTS submissions (
    confirmation_id TEXT PRIMARY KEY,
    customer_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    sends INTEGER NOT NULL DEFAULT 0,
    return_id INTEGER,
    return_number TEXT,
    message TEXT,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_requests (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    customer_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class Confirmation:
    confirmation_id: str
    thread_id: str
    customer_id: int
    tool_call_id: str
    order_id: int
    proposal: dict[str, Any]


@dataclass(frozen=True)
class Submission:
    confirmation_id: str
    customer_id: int
    order_id: int
    status: str
    sends: int
    return_id: int | None
    return_number: str | None
    message: str | None
    started_at: float
    updated_at: float


@dataclass(frozen=True)
class PendingRequest:
    id: str
    thread_id: str
    customer_id: int
    status: str
    attempts: int
    expires_at: float


class Store:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._db = conn

    @classmethod
    async def open(cls, path: Path) -> "Store":
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.executescript(SCHEMA)
        return cls(conn)

    async def close(self) -> None:
        await self._db.close()

    # threads ---------------------------------------------------------------

    async def create_thread(self, customer_id: int) -> str:
        thread_id = uuid.uuid4().hex
        await self._db.execute(
            "INSERT INTO threads VALUES (?, ?, ?)",
            (thread_id, customer_id, time.time()),
        )
        return thread_id

    async def thread_owner(self, thread_id: str) -> int | None:
        async with self._db.execute(
            "SELECT customer_id FROM threads WHERE thread_id = ?", (thread_id,)
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else int(row["customer_id"])

    # messages --------------------------------------------------------------

    async def add_message(
        self,
        thread_id: str,
        role: str,
        kind: str,
        content: str,
        payload: dict[str, Any] | None = None,
    ) -> int:
        cur = await self._db.execute(
            "INSERT INTO messages (thread_id, role, kind, content, payload, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                thread_id,
                role,
                kind,
                content,
                json.dumps(payload, ensure_ascii=False)
                if payload is not None
                else None,
                time.time(),
            ),
        )
        return int(cur.lastrowid or 0)

    async def messages(self, thread_id: str, after_id: int = 0) -> list[dict[str, Any]]:
        async with self._db.execute(
            "SELECT id, role, kind, content, payload, created_at FROM messages"
            " WHERE thread_id = ? AND id > ? ORDER BY id",
            (thread_id, after_id),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "id": r["id"],
                "role": r["role"],
                "kind": r["kind"],
                "content": r["content"],
                "payload": json.loads(r["payload"]) if r["payload"] else None,
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # confirmations ---------------------------------------------------------

    async def get_or_create_confirmation(
        self,
        thread_id: str,
        customer_id: int,
        tool_call_id: str,
        order_id: int,
        proposal: dict[str, Any],
    ) -> Confirmation:
        """One confirmation per (thread, tool call): the tool reruns on resume (001 D19)."""
        await self._db.execute(
            "INSERT OR IGNORE INTO confirmations (confirmation_id, thread_id, customer_id,"
            " tool_call_id, order_id, proposal, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                thread_id,
                customer_id,
                tool_call_id,
                order_id,
                json.dumps(proposal, ensure_ascii=False),
                time.time(),
            ),
        )
        async with self._db.execute(
            "SELECT * FROM confirmations WHERE thread_id = ? AND tool_call_id = ?",
            (thread_id, tool_call_id),
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        return _confirmation(row)

    async def find_confirmation(
        self, thread_id: str, tool_call_id: str
    ) -> Confirmation | None:
        async with self._db.execute(
            "SELECT * FROM confirmations WHERE thread_id = ? AND tool_call_id = ?",
            (thread_id, tool_call_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _confirmation(row)

    async def get_confirmation(
        self, confirmation_id: str, thread_id: str, customer_id: int
    ) -> Confirmation | None:
        async with self._db.execute(
            "SELECT * FROM confirmations WHERE confirmation_id = ?"
            " AND thread_id = ? AND customer_id = ?",
            (confirmation_id, thread_id, customer_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _confirmation(row)

    async def set_told(self, confirmation_id: str, kind: str) -> None:
        """The outcome kind the customer was last told for this confirmation."""
        await self._db.execute(
            "UPDATE confirmations SET told_kind = ? WHERE confirmation_id = ?",
            (kind, confirmation_id),
        )

    async def told_kind(self, confirmation_id: str) -> str | None:
        async with self._db.execute(
            "SELECT told_kind FROM confirmations WHERE confirmation_id = ?", (confirmation_id,)
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else row["told_kind"]

    # submissions (001 D2) --------------------------------------------------

    async def claim_submission(
        self, confirmation_id: str, customer_id: int, order_id: int
    ) -> bool:
        """Insert a ``sending`` row. False if the confirmation already has one."""
        now = time.time()
        try:
            await self._db.execute(
                "INSERT INTO submissions (confirmation_id, customer_id, order_id, status,"
                " sends, started_at, updated_at) VALUES (?, ?, ?, 'sending', 0, ?, ?)",
                (confirmation_id, customer_id, order_id, now, now),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    async def get_submission(
        self, confirmation_id: str, customer_id: int
    ) -> Submission | None:
        async with self._db.execute(
            "SELECT * FROM submissions WHERE confirmation_id = ? AND customer_id = ?",
            (confirmation_id, customer_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _submission(row)

    async def get_submission_by_id(self, confirmation_id: str) -> Submission | None:
        """For the request that owns the row; callers from outside use get_submission."""
        async with self._db.execute(
            "SELECT * FROM submissions WHERE confirmation_id = ?", (confirmation_id,)
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _submission(row)

    async def take_over_submission(
        self, confirmation_id: str, customer_id: int, expected_updated_at: float
    ) -> bool:
        """Move a row back to ``sending`` if nobody touched it since it was read.

        Two requests that both found the row uncertain or stale race here; the
        compare-and-set lets one of them reconcile and the other wait.
        """
        now = time.time()
        cur = await self._db.execute(
            "UPDATE submissions SET status = 'sending', started_at = ?, updated_at = ?"
            " WHERE confirmation_id = ? AND customer_id = ? AND updated_at = ?",
            (now, now, confirmation_id, customer_id, expected_updated_at),
        )
        return cur.rowcount == 1

    async def count_send(self, confirmation_id: str) -> None:
        await self._db.execute(
            "UPDATE submissions SET sends = sends + 1, updated_at = ? WHERE confirmation_id = ?",
            (time.time(), confirmation_id),
        )

    async def uncount_send(self, confirmation_id: str) -> None:
        """Take back a send the shop refused before acting on it (401)."""
        await self._db.execute(
            "UPDATE submissions SET sends = sends - 1, updated_at = ? WHERE confirmation_id = ?",
            (time.time(), confirmation_id),
        )

    async def finish_submission(
        self,
        confirmation_id: str,
        status: str,
        *,
        return_id: int | None = None,
        return_number: str | None = None,
        message: str | None = None,
    ) -> None:
        await self._db.execute(
            "UPDATE submissions SET status = ?, return_id = ?, return_number = ?,"
            " message = ?, updated_at = ? WHERE confirmation_id = ?",
            (status, return_id, return_number, message, time.time(), confirmation_id),
        )

    async def delete_submission(self, confirmation_id: str) -> None:
        await self._db.execute(
            "DELETE FROM submissions WHERE confirmation_id = ?", (confirmation_id,)
        )

    # pending requests (001 D3, D8) -----------------------------------------

    async def add_pending(
        self, thread_id: str, customer_id: int, expires_at: float
    ) -> str:
        pending_id = uuid.uuid4().hex
        now = time.time()
        await self._db.execute(
            "INSERT INTO pending_requests VALUES (?, ?, ?, 'pending', 0, ?, ?, ?)",
            (pending_id, thread_id, customer_id, expires_at, now, now),
        )
        return pending_id

    async def get_pending(self, pending_id: str) -> PendingRequest | None:
        async with self._db.execute(
            "SELECT * FROM pending_requests WHERE id = ?", (pending_id,)
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _pending(row)

    async def pending_for_thread(self, thread_id: str) -> PendingRequest | None:
        async with self._db.execute(
            "SELECT * FROM pending_requests WHERE thread_id = ? AND status = 'pending'",
            (thread_id,),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else _pending(row)

    async def update_pending(self, pending_id: str, status: str, attempts: int) -> None:
        await self._db.execute(
            "UPDATE pending_requests SET status = ?, attempts = ?, updated_at = ? WHERE id = ?",
            (status, attempts, time.time(), pending_id),
        )

    async def unanswered_threads(self) -> list[str]:
        """Threads whose latest message is the customer's: at startup, a turn
        the last process never finished (001 D3)."""
        async with self._db.execute(
            "SELECT m.thread_id FROM messages m JOIN ("
            " SELECT thread_id, MAX(id) AS last FROM messages GROUP BY thread_id"
            ") t ON m.id = t.last WHERE m.role = 'customer'"
        ) as cur:
            rows = await cur.fetchall()
        return [r["thread_id"] for r in rows]

    async def all_pending(self) -> list[PendingRequest]:
        async with self._db.execute(
            "SELECT * FROM pending_requests WHERE status = 'pending'"
        ) as cur:
            rows = await cur.fetchall()
        return [_pending(r) for r in rows]


def _confirmation(row: sqlite3.Row) -> Confirmation:
    return Confirmation(
        row["confirmation_id"],
        row["thread_id"],
        int(row["customer_id"]),
        row["tool_call_id"],
        int(row["order_id"]),
        json.loads(row["proposal"]),
    )


def _submission(row: sqlite3.Row) -> Submission:
    return Submission(
        row["confirmation_id"],
        int(row["customer_id"]),
        int(row["order_id"]),
        row["status"],
        int(row["sends"]),
        row["return_id"],
        row["return_number"],
        row["message"],
        float(row["started_at"]),
        float(row["updated_at"]),
    )


def _pending(row: sqlite3.Row) -> PendingRequest:
    return PendingRequest(
        row["id"],
        row["thread_id"],
        int(row["customer_id"]),
        row["status"],
        int(row["attempts"]),
        float(row["expires_at"]),
    )

"""Review API (FastAPI).

Auth: the caller's id comes from the X-User-ID header; roles come from the reporting
database's approvers.csv. Missing header -> 401; unknown user or action not allowed -> 403.

Workflow
  pending_specialist --approve (quote_specialist)--> approved          (routing_status specialist_only)
                                                 --> pending_approver  (otherwise)
  pending_approver   --approve (the routed approver_id only)--> approved
  pending_specialist / pending_approver --reject (same permission as approve)--> rejected
  duplicate, approved, rejected: no further actions (409)

Every action updates the approvals row, the quote status, and writes an audit row.

Run: uvicorn app.api:app --reload
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from app.config import load_settings
from app.db import (
    DECISION_APPROVED,
    DECISION_PENDING,
    DECISION_REJECTED,
    QUOTE_DUPLICATE,
    QUOTE_PENDING_SPECIALIST,
    STAGE_APPROVER,
    STAGE_SPECIALIST,
    connect,
)
from app.pipeline import dumps_two_decimals
from app.reference_data import Approver, ReferenceData, load_reference_data
from app.routing import STATUS_SPECIALIST_ONLY

QUOTE_PENDING_APPROVER = "pending_approver"
QUOTE_APPROVED = "approved"
QUOTE_REJECTED = "rejected"

ROLE_QUOTE_SPECIALIST = "quote_specialist"

ACTION_APPROVE = "approve"
ACTION_REJECT = "reject"


class TwoDecimalJSONResponse(JSONResponse):
    """Writes Decimals as JSON numbers with 2 decimals. Endpoints return it directly,
    because FastAPI would otherwise turn Decimals into floats before rendering."""

    def render(self, content: Any) -> bytes:
        return dumps_two_decimals(content, indent=None).encode("utf-8")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _quote_out(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "draft_id": row["draft_id"],
        "status": row["status"],
        "routing_status": row["routing_status"],
        "net_total": _dec(row["net_total"]),
        "effective_discount_pct": _dec(row["effective_discount_pct"]),
        "approver_id": row["approver_id"],
        "specialist_review_flags": json.loads(row["flags"]),
        "duplicate_of": row["duplicate_of"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def create_app(
    database_path: Path | str,
    ref: ReferenceData,
    clock: Callable[[], datetime] = _utc_now,
) -> FastAPI:
    app = FastAPI(title="Ridgeline quote review API", default_response_class=TwoDecimalJSONResponse)

    def get_conn() -> Iterator[sqlite3.Connection]:
        conn = connect(database_path)
        try:
            yield conn
        finally:
            conn.close()

    def current_user(x_user_id: str | None = Header(default=None)) -> Approver:
        if not x_user_id or not x_user_id.strip():
            raise HTTPException(401, "X-User-ID header is required")
        user = ref.approvers.get(x_user_id.strip())
        if user is None:
            raise HTTPException(403, f"unknown user {x_user_id.strip()}")
        return user

    def load_quote(conn: sqlite3.Connection, draft_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            raise HTTPException(404, f"quote {draft_id} not found")
        return row

    def check_can_act(quote: sqlite3.Row, user: Approver, action: str) -> str:
        """Return the approval stage the user may act on, or raise 409/403."""
        status = quote["status"]
        if status == QUOTE_DUPLICATE:
            raise HTTPException(409, f"{quote['draft_id']} is a duplicate of {quote['duplicate_of']}; it cannot be {action}d")
        if status == QUOTE_PENDING_SPECIALIST:
            if user.role != ROLE_QUOTE_SPECIALIST:
                raise HTTPException(403, f"only a quote specialist can {action} at the specialist stage")
            return STAGE_SPECIALIST
        if status == QUOTE_PENDING_APPROVER:
            if user.approver_id != quote["approver_id"]:
                raise HTTPException(403, f"only the routed approver {quote['approver_id']} can {action} this quote")
            return STAGE_APPROVER
        raise HTTPException(409, f"{quote['draft_id']} is already {status}")

    def act(conn: sqlite3.Connection, draft_id: str, user: Approver, action: str) -> dict[str, Any]:
        quote = load_quote(conn, draft_id)
        stage = check_can_act(quote, user, action)
        before = quote["status"]
        if action == ACTION_REJECT:
            decision, after = DECISION_REJECTED, QUOTE_REJECTED
        elif stage == STAGE_SPECIALIST and quote["routing_status"] != STATUS_SPECIALIST_ONLY:
            decision, after = DECISION_APPROVED, QUOTE_PENDING_APPROVER
        else:
            decision, after = DECISION_APPROVED, QUOTE_APPROVED
        ts = clock().isoformat()

        with conn:
            # Conditional update guards against two reviewers acting at the same time.
            cur = conn.execute(
                "UPDATE quotes SET status = ?, updated_at = ? WHERE draft_id = ? AND status = ?",
                (after, ts, draft_id, before),
            )
            if cur.rowcount != 1:
                raise HTTPException(409, f"{draft_id} changed while processing; reload and retry")
            cur = conn.execute(
                """UPDATE approvals SET decision = ?, user_id = ?, decided_at = ?
                   WHERE id = (SELECT id FROM approvals WHERE draft_id = ? AND stage = ? AND decision = ?
                               ORDER BY id DESC LIMIT 1)""",
                (decision, user.approver_id, ts, draft_id, stage, DECISION_PENDING),
            )
            if cur.rowcount != 1:  # no pending request row (should not happen): record the decision anyway
                conn.execute(
                    """INSERT INTO approvals (draft_id, stage, decision, user_id, decided_at, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (draft_id, stage, decision, user.approver_id, ts, ts),
                )
            if after == QUOTE_PENDING_APPROVER:
                conn.execute(
                    """INSERT INTO approvals (draft_id, stage, decision, user_id, decided_at, created_at)
                       VALUES (?, ?, ?, NULL, NULL, ?)""",
                    (draft_id, STAGE_APPROVER, DECISION_PENDING, ts),
                )
            conn.execute(
                """INSERT INTO audit_log (draft_id, user_id, action, field, before_value, after_value, at)
                   VALUES (?, ?, ?, 'status', ?, ?, ?)""",
                (draft_id, user.approver_id, action, before, after, ts),
            )
        return _quote_out(load_quote(conn, draft_id))

    @app.get("/quotes")
    def list_quotes(
        status: str | None = Query(default=None),
        user: Approver = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        if status is None:
            rows = conn.execute("SELECT * FROM quotes ORDER BY draft_id").fetchall()
        else:
            rows = conn.execute("SELECT * FROM quotes WHERE status = ? ORDER BY draft_id", (status,)).fetchall()
        return TwoDecimalJSONResponse([_quote_out(r) for r in rows])

    @app.get("/quotes/{draft_id}")
    def get_quote(
        draft_id: str,
        user: Approver = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        out = _quote_out(load_quote(conn, draft_id))
        out["approvals"] = [
            dict(r)
            for r in conn.execute(
                "SELECT stage, decision, user_id, decided_at, created_at FROM approvals WHERE draft_id = ? ORDER BY id",
                (draft_id,),
            )
        ]
        out["audit_log"] = [
            dict(r)
            for r in conn.execute(
                "SELECT user_id, action, field, before_value, after_value, at FROM audit_log WHERE draft_id = ? ORDER BY id",
                (draft_id,),
            )
        ]
        return TwoDecimalJSONResponse(out)

    @app.post("/quotes/{draft_id}/approve")
    def approve(
        draft_id: str,
        user: Approver = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        return TwoDecimalJSONResponse(act(conn, draft_id, user, ACTION_APPROVE))

    @app.post("/quotes/{draft_id}/reject")
    def reject(
        draft_id: str,
        user: Approver = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        return TwoDecimalJSONResponse(act(conn, draft_id, user, ACTION_REJECT))

    @app.post("/quotes/{draft_id}/edit", status_code=501)
    def edit(draft_id: str, user: Approver = Depends(current_user)):
        raise HTTPException(
            501,
            "Editing is not implemented yet. An edit would change the draft lines or discount, "
            "then re-price the quote, re-check stock, re-route it for approval and reset the "
            "approvals, recording before/after values of every edited field in the audit log.",
        )

    return app


def _app_from_settings() -> FastAPI:
    settings = load_settings()
    return create_app(settings.database_path, load_reference_data(settings.reporting_db_path))


app = _app_from_settings()

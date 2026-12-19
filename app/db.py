"""SQLite store for quotes, approvals and the audit log (the service's own DB).

The reporting database is never written; this is a separate file (DATABASE_PATH).
Money and percentages are stored as TEXT with 2 decimals so Decimal values round-trip exactly.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Iterable

from app.pipeline import STATUS_DUPLICATE, DraftResult

QUOTE_PENDING_SPECIALIST = "pending_specialist"
QUOTE_DUPLICATE = "duplicate"

STAGE_SPECIALIST = "specialist"
STAGE_APPROVER = "approver"

DECISION_PENDING = "pending"
DECISION_APPROVED = "approved"
DECISION_REJECTED = "rejected"

SYSTEM_USER = "system"
ACTION_PROCESSED = "processed"

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id                TEXT PRIMARY KEY,
    status                  TEXT NOT NULL,
    routing_status          TEXT,            -- specialist_only | approver_required | duplicate
    net_total               TEXT,
    effective_discount_pct  TEXT,
    approver_id             TEXT,
    flags                   TEXT NOT NULL DEFAULT '[]',   -- JSON [{"line": int|null, "reason": str}]
    duplicate_of            TEXT REFERENCES quotes(draft_id),
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id    TEXT NOT NULL REFERENCES quotes(draft_id),
    stage       TEXT NOT NULL CHECK (stage IN ('specialist', 'approver')),
    decision    TEXT NOT NULL CHECK (decision IN ('pending', 'approved', 'rejected')),
    user_id     TEXT,                        -- who decided; NULL while pending
    decided_at  TEXT,                        -- when decided; NULL while pending
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_draft ON approvals(draft_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id      TEXT NOT NULL REFERENCES quotes(draft_id),
    user_id       TEXT NOT NULL,
    action        TEXT NOT NULL,
    field         TEXT,
    before_value  TEXT,
    after_value   TEXT,
    at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_draft ON audit_log(draft_id);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(value.quantize(Decimal("0.01")))


def save_pipeline_results(
    conn: sqlite3.Connection, results: Iterable[DraftResult], now: datetime
) -> dict[str, int]:
    """Store pipeline results as quotes, in one transaction.

    New quotes start as pending_specialist and get a pending specialist approval request;
    duplicates start as duplicate and get no approval. Each stored quote gets one audit row
    (user system, action processed, status None -> first status). Drafts already in the
    store are left untouched, so re-running is safe.
    """
    ts = now.isoformat()
    counts = {"inserted": 0, "skipped_existing": 0, "approvals": 0, "audit": 0}
    with conn:
        for r in results:
            exists = conn.execute("SELECT 1 FROM quotes WHERE draft_id = ?", (r.draft_id,)).fetchone()
            if exists:
                counts["skipped_existing"] += 1
                continue

            is_dup = r.status == STATUS_DUPLICATE
            status = QUOTE_DUPLICATE if is_dup else QUOTE_PENDING_SPECIALIST
            conn.execute(
                """INSERT INTO quotes (draft_id, status, routing_status, net_total,
                       effective_discount_pct, approver_id, flags, duplicate_of, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    r.draft_id,
                    status,
                    r.status,
                    _money(r.net_total),
                    _money(r.effective_discount_pct),
                    r.approver_id,
                    json.dumps([dict(f) for f in r.specialist_review_flags]),
                    r.duplicate_of,
                    ts,
                    ts,
                ),
            )
            counts["inserted"] += 1

            if not is_dup:
                conn.execute(
                    """INSERT INTO approvals (draft_id, stage, decision, user_id, decided_at, created_at)
                       VALUES (?, ?, ?, NULL, NULL, ?)""",
                    (r.draft_id, STAGE_SPECIALIST, DECISION_PENDING, ts),
                )
                counts["approvals"] += 1

            conn.execute(
                """INSERT INTO audit_log (draft_id, user_id, action, field, before_value, after_value, at)
                   VALUES (?, ?, ?, 'status', NULL, ?, ?)""",
                (r.draft_id, SYSTEM_USER, ACTION_PROCESSED, status, ts),
            )
            counts["audit"] += 1
    return counts

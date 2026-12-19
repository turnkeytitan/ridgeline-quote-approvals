import json
import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import PROJECT_ROOT, load_approval_rules
from app.db import connect, save_pipeline_results
from app.pipeline import run_pipeline
from app.reference_data import load_reference_data
from tests.test_pipeline import FIXTURE_LIKE, FakeStock

ACTION_TIME = datetime(2026, 10, 12, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def ref():
    return load_reference_data(PROJECT_ROOT / "data" / "reporting_db")


@pytest.fixture
def db_path(tmp_path, ref):
    rules = load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")
    drafts = json.loads((PROJECT_ROOT / "data" / "draft_quotes.json").read_text(encoding="utf-8"))["drafts"]
    path = tmp_path / "api.db"
    conn = connect(path)
    save_pipeline_results(conn, run_pipeline(drafts, ref, rules, FakeStock(FIXTURE_LIKE)), rules.current_time)
    conn.close()
    return path


@pytest.fixture
def client(db_path, ref):
    return TestClient(create_app(db_path, ref, clock=lambda: ACTION_TIME))


def as_user(uid):
    return {"X-User-ID": uid}


def db_rows(db_path, sql, *args):
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def audit(db_path, draft_id):
    return [
        (r["user_id"], r["action"], r["before_value"], r["after_value"], r["at"])
        for r in db_rows(db_path, "SELECT * FROM audit_log WHERE draft_id = ? ORDER BY id", draft_id)
    ]


def approvals(db_path, draft_id):
    return [
        (r["stage"], r["decision"], r["user_id"], r["decided_at"])
        for r in db_rows(db_path, "SELECT * FROM approvals WHERE draft_id = ? ORDER BY id", draft_id)
    ]


T = ACTION_TIME.isoformat()
PROCESSED_AT = "2026-10-12T09:30:00-05:00"


# --- auth --------------------------------------------------------------------

@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/quotes"),
        ("get", "/quotes/DQ-24101"),
        ("post", "/quotes/DQ-24101/approve"),
        ("post", "/quotes/DQ-24101/reject"),
        ("post", "/quotes/DQ-24101/edit"),
    ],
)
def test_missing_header_is_401(client, method, path):
    assert getattr(client, method)(path).status_code == 401
    assert getattr(client, method)(path, headers={"X-User-ID": "  "}).status_code == 401


def test_unknown_user_is_403(client, db_path):
    assert client.get("/quotes", headers=as_user("X99")).status_code == 403
    r = client.post("/quotes/DQ-24101/approve", headers=as_user("X99"))
    assert r.status_code == 403
    assert db_rows(db_path, "SELECT status FROM quotes WHERE draft_id='DQ-24101'")[0]["status"] == "pending_specialist"


# --- reading -----------------------------------------------------------------

def test_list_quotes_and_status_filter(client):
    r = client.get("/quotes", headers=as_user("S01"))
    assert r.status_code == 200 and len(r.json()) == 10
    pending = client.get("/quotes", params={"status": "pending_specialist"}, headers=as_user("S01")).json()
    assert len(pending) == 9
    dup = client.get("/quotes", params={"status": "duplicate"}, headers=as_user("U05")).json()
    assert [q["draft_id"] for q in dup] == ["DQ-24110"]
    assert dup[0]["duplicate_of"] == "DQ-24102"


def test_get_quote_keeps_two_decimals(client):
    r = client.get("/quotes/DQ-24104", headers=as_user("S01"))
    assert r.status_code == 200
    assert '"net_total": 2191.00' in r.text
    body = r.json()
    assert body["approver_id"] == "U05"
    assert body["approvals"] == [
        {"stage": "specialist", "decision": "pending", "user_id": None, "decided_at": None, "created_at": PROCESSED_AT}
    ]
    assert body["specialist_review_flags"][0]["line"] == 1


def test_get_unknown_quote_is_404(client):
    assert client.get("/quotes/NOPE", headers=as_user("S01")).status_code == 404


# --- flows -------------------------------------------------------------------

def test_specialist_only_flow(client, db_path):
    r = client.post("/quotes/DQ-24101/approve", headers=as_user("S01"))
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert approvals(db_path, "DQ-24101") == [("specialist", "approved", "S01", T)]
    assert audit(db_path, "DQ-24101") == [
        ("system", "processed", None, "pending_specialist", PROCESSED_AT),
        ("S01", "approve", "pending_specialist", "approved", T),
    ]


def test_manager_flow(client, db_path):
    url = "/quotes/DQ-24102/approve"                # 18%, routed to U01
    assert client.post(url, headers=as_user("U01")).status_code == 403   # approver before specialist

    r = client.post(url, headers=as_user("S02"))
    assert r.status_code == 200 and r.json()["status"] == "pending_approver"
    assert approvals(db_path, "DQ-24102") == [
        ("specialist", "approved", "S02", T),
        ("approver", "pending", None, None),
    ]

    assert client.post(url, headers=as_user("S01")).status_code == 403   # specialist at approver stage
    assert client.post(url, headers=as_user("U03")).status_code == 403   # other region's manager
    assert client.post(url, headers=as_user("U05")).status_code == 403   # VP is not the routed approver

    r = client.post(url, headers=as_user("U01"))
    assert r.status_code == 200 and r.json()["status"] == "approved"
    assert approvals(db_path, "DQ-24102") == [
        ("specialist", "approved", "S02", T),
        ("approver", "approved", "U01", T),
    ]
    assert audit(db_path, "DQ-24102") == [
        ("system", "processed", None, "pending_specialist", PROCESSED_AT),
        ("S02", "approve", "pending_specialist", "pending_approver", T),
        ("U01", "approve", "pending_approver", "approved", T),
    ]
    assert client.post(url, headers=as_user("U01")).status_code == 409   # already approved


def test_out_of_office_manager_cannot_approve_backup_can(client):
    url = "/quotes/DQ-24106/approve"                # Central, U02 out -> routed to U04
    client.post(url, headers=as_user("S01"))
    assert client.post(url, headers=as_user("U02")).status_code == 403
    assert client.post(url, headers=as_user("U04")).json()["status"] == "approved"


def test_reject_at_specialist_stage(client, db_path):
    r = client.post("/quotes/DQ-24105/reject", headers=as_user("S03"))
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert approvals(db_path, "DQ-24105") == [("specialist", "rejected", "S03", T)]
    assert audit(db_path, "DQ-24105")[-1] == ("S03", "reject", "pending_specialist", "rejected", T)
    assert client.post("/quotes/DQ-24105/approve", headers=as_user("S01")).status_code == 409


def test_reject_at_approver_stage(client, db_path):
    client.post("/quotes/DQ-24103/approve", headers=as_user("S01"))   # 26.22% -> VP U05
    assert client.post("/quotes/DQ-24103/reject", headers=as_user("U01")).status_code == 403
    r = client.post("/quotes/DQ-24103/reject", headers=as_user("U05"))
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert approvals(db_path, "DQ-24103") == [
        ("specialist", "approved", "S01", T),
        ("approver", "rejected", "U05", T),
    ]
    assert audit(db_path, "DQ-24103")[-1] == ("U05", "reject", "pending_approver", "rejected", T)


def test_non_specialist_cannot_sign_first(client):
    for uid in ("U01", "U04", "U05"):
        assert client.post("/quotes/DQ-24108/approve", headers=as_user(uid)).status_code == 403
        assert client.post("/quotes/DQ-24108/reject", headers=as_user(uid)).status_code == 403


def test_duplicates_cannot_be_approved_or_rejected(client, db_path):
    for action in ("approve", "reject"):
        r = client.post(f"/quotes/DQ-24110/{action}", headers=as_user("S01"))
        assert r.status_code == 409 and "duplicate" in r.json()["detail"]
    assert approvals(db_path, "DQ-24110") == []
    assert audit(db_path, "DQ-24110") == [("system", "processed", None, "duplicate", PROCESSED_AT)]


def test_forbidden_actions_change_nothing(client, db_path):
    before = (approvals(db_path, "DQ-24102"), audit(db_path, "DQ-24102"))
    client.post("/quotes/DQ-24102/approve", headers=as_user("U01"))
    client.post("/quotes/DQ-24102/reject", headers=as_user("U05"))
    assert (approvals(db_path, "DQ-24102"), audit(db_path, "DQ-24102")) == before


def test_approve_unknown_quote_is_404(client):
    assert client.post("/quotes/NOPE/approve", headers=as_user("S01")).status_code == 404


def test_edit_is_a_501_stub(client, db_path):
    r = client.post("/quotes/DQ-24101/edit", headers=as_user("S01"))
    assert r.status_code == 501
    detail = r.json()["detail"]
    assert "re-price" in detail and "re-route" in detail
    assert len(audit(db_path, "DQ-24101")) == 1

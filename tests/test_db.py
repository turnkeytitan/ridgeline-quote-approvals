import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.config import PROJECT_ROOT, load_approval_rules
from app.db import connect, save_pipeline_results
from app.pipeline import DEFAULT_OUTPUT_PATH, run_pipeline
from app.reference_data import load_reference_data
from tests.test_pipeline import FIXTURE_LIKE, FakeStock

NOW = datetime(2026, 10, 12, 9, 30, tzinfo=timezone(timedelta(hours=-5)))


@pytest.fixture(scope="module")
def results():
    rules = load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")
    ref = load_reference_data(PROJECT_ROOT / "data" / "reporting_db")
    drafts = json.loads((PROJECT_ROOT / "data" / "draft_quotes.json").read_text(encoding="utf-8"))["drafts"]
    return run_pipeline(drafts, ref, rules, FakeStock(FIXTURE_LIKE))


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "test.db")
    yield c
    c.close()


def rows(conn, sql, *args):
    return [dict(r) for r in conn.execute(sql, args)]


def test_default_output_path_is_outputs_folder():
    assert DEFAULT_OUTPUT_PATH == PROJECT_ROOT / "outputs" / "routing_results.json"


def test_schema_created(conn):
    tables = {r["name"] for r in rows(conn, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"quotes", "approvals", "audit_log"} <= tables


def test_quotes_saved_with_first_status(conn, results):
    counts = save_pipeline_results(conn, results, NOW)
    assert counts == {"inserted": 10, "skipped_existing": 0, "approvals": 9, "audit": 10}

    q = {r["draft_id"]: r for r in rows(conn, "SELECT * FROM quotes ORDER BY draft_id")}
    assert len(q) == 10
    assert {k for k, v in q.items() if v["status"] == "duplicate"} == {"DQ-24110"}
    assert all(v["status"] == "pending_specialist" for k, v in q.items() if k != "DQ-24110")

    dup = q["DQ-24110"]
    assert dup["duplicate_of"] == "DQ-24102"
    assert dup["net_total"] is dup["effective_discount_pct"] is dup["approver_id"] is None
    assert json.loads(dup["flags"]) == []

    assert q["DQ-24104"]["net_total"] == "2191.00"          # 2 decimals kept as text
    assert q["DQ-24107"]["effective_discount_pct"] == "15.38"
    assert q["DQ-24106"]["approver_id"] == "U04"
    assert q["DQ-24101"]["approver_id"] is None
    assert q["DQ-24101"]["routing_status"] == "specialist_only"
    assert json.loads(q["DQ-24109"]["flags"]) == [
        {"line": 3, "reason": "extraction confidence 0.79 below minimum 0.85"},
        {"line": 6, "reason": "stock reading older than 24h (as_of 2026-10-10T08:00:00-05:00)"},
    ]


def test_one_pending_specialist_approval_per_new_quote_none_for_duplicates(conn, results):
    save_pipeline_results(conn, results, NOW)
    a = rows(conn, "SELECT draft_id, stage, decision, user_id, decided_at FROM approvals ORDER BY draft_id")
    assert len(a) == 9
    assert "DQ-24110" not in {r["draft_id"] for r in a}
    assert all(
        (r["stage"], r["decision"], r["user_id"], r["decided_at"]) == ("specialist", "pending", None, None)
        for r in a
    )


def test_one_audit_row_per_quote(conn, results):
    save_pipeline_results(conn, results, NOW)
    log = rows(conn, "SELECT * FROM audit_log ORDER BY id")
    assert [r["draft_id"] for r in log] == [r.draft_id for r in results]   # pipeline order
    for r in log:
        assert (r["user_id"], r["action"], r["field"], r["before_value"]) == ("system", "processed", "status", None)
        assert r["at"] == "2026-10-12T09:30:00-05:00"
    after = {r["draft_id"]: r["after_value"] for r in log}
    assert after["DQ-24110"] == "duplicate"
    assert after["DQ-24101"] == "pending_specialist"


def test_resave_is_idempotent(conn, results):
    save_pipeline_results(conn, results, NOW)
    counts = save_pipeline_results(conn, results, NOW)
    assert counts == {"inserted": 0, "skipped_existing": 10, "approvals": 0, "audit": 0}
    assert rows(conn, "SELECT COUNT(*) n FROM quotes")[0]["n"] == 10
    assert rows(conn, "SELECT COUNT(*) n FROM approvals")[0]["n"] == 9
    assert rows(conn, "SELECT COUNT(*) n FROM audit_log")[0]["n"] == 10


def test_constraints(conn, results):
    save_pipeline_results(conn, results, NOW)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO approvals (draft_id, stage, decision, created_at) VALUES ('DQ-24101', 'boss', 'pending', 'x')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO approvals (draft_id, stage, decision, created_at) VALUES ('NOPE', 'specialist', 'pending', 'x')"
        )


def test_failed_save_rolls_back(conn, results):
    broken = list(results[:3]) + [None]   # 4th item blows up mid-transaction
    with pytest.raises(AttributeError):
        save_pipeline_results(conn, broken, NOW)
    assert rows(conn, "SELECT COUNT(*) n FROM quotes")[0]["n"] == 0
    assert rows(conn, "SELECT COUNT(*) n FROM audit_log")[0]["n"] == 0

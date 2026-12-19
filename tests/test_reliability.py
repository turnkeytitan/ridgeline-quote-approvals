import hashlib
import json
import socket
import subprocess
import sys
from datetime import datetime, timedelta

import pytest

from app.config import PROJECT_ROOT, load_approval_rules
from app.pipeline import run_pipeline
from app.reference_data import load_reference_data
from scripts.run_reliability import make_old_export_copy, summarize
from tests.test_pipeline import FIXTURE_LIKE, FakeStock

REPORTING_DB = PROJECT_ROOT / "data" / "reporting_db"
SCRIPT = PROJECT_ROOT / "scripts" / "run_reliability.py"


def _snapshot(folder):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def rules():
    return load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")


@pytest.fixture(scope="module")
def drafts():
    return json.loads((PROJECT_ROOT / "data" / "draft_quotes.json").read_text(encoding="utf-8"))["drafts"]


def test_old_export_flags_every_quote_but_routes_all(tmp_path, rules, drafts):
    before = _snapshot(REPORTING_DB)
    exported_at = (rules.current_time - timedelta(days=3)).isoformat()
    copy = make_old_export_copy(REPORTING_DB, tmp_path / "reporting_db", exported_at)

    ref = load_reference_data(copy)
    assert ref.export_metadata.exported_at == datetime.fromisoformat(exported_at)
    assert _snapshot(REPORTING_DB) == before          # real data untouched

    results = run_pipeline(drafts, ref, rules, FakeStock(FIXTURE_LIKE))
    s = summarize("old export", results)

    assert s.ok and s.blocked == []
    assert len(s.routed) == 9 and s.duplicates == ["DQ-24110"]
    assert s.stale_report == s.routed                  # every routed quote gets the whole-quote flag
    for r in results:
        if r.status != "duplicate":
            stale = [f for f in r.specialist_review_flags if f["reason"].startswith("reporting export older than 36h")]
            assert stale == [{"line": None, "reason": f"reporting export older than 36h (exported_at {exported_at})"}]

    # Routing itself does not change because of the old export.
    fresh = {r.draft_id: (r.status, r.approver_id) for r in run_pipeline(drafts, load_reference_data(REPORTING_DB), rules, FakeStock(FIXTURE_LIKE))}
    assert {r.draft_id: (r.status, r.approver_id) for r in results} == fresh


def test_script_end_to_end():
    """Runs the real script: both mocks as subprocesses on free ports, no latency, no backoff."""
    before = _snapshot(REPORTING_DB)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--down-port", str(_free_port()), "--normal-port", str(_free_port()),
         "--backoff", "0", "--latency-ms", "0"],
        capture_output=True, text=True, timeout=120, cwd=PROJECT_ROOT,
    )
    out = proc.stdout
    assert proc.returncode == 0, out + proc.stderr
    assert _snapshot(REPORTING_DB) == before

    run1, run2 = out.split("== Run 2")
    assert "routed: 9  duplicates: 1  blocked: 0" in run1
    assert "stock unavailable after retries: DQ-24101, DQ-24102, DQ-24103, DQ-24104, DQ-24105, DQ-24106, DQ-24107, DQ-24108, DQ-24109" in run1
    assert "stale report (old export):       none" in run1

    assert "routed: 9  duplicates: 1  blocked: 0" in run2
    assert "stale report (old export):       DQ-24101, DQ-24102, DQ-24103, DQ-24104, DQ-24105, DQ-24106, DQ-24107, DQ-24108, DQ-24109" in run2
    assert "stale stock:                     DQ-24104, DQ-24109" in run2
    assert "out of stock:                    DQ-24108" in run2
    assert "not found:                       DQ-24103" in run2
    assert out.rstrip().endswith("RESULT: PASS")

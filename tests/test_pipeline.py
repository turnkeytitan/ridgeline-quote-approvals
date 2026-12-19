import copy
import dataclasses
import json
from decimal import Decimal

import pytest

from app.config import PROJECT_ROOT, load_approval_rules
from app.duplicates import find_duplicates
from app.pipeline import STATUS_DUPLICATE, run_pipeline, to_json
from app.reference_data import load_reference_data
from app.stock_client import (
    FLAG_NOT_FOUND,
    FLAG_OUT_OF_STOCK,
    FLAG_UNAVAILABLE,
    STATUS_NOT_FOUND,
    STATUS_OK,
    STATUS_OUT_OF_STOCK,
    STATUS_STALE,
    STATUS_UNAVAILABLE,
    StockResult,
)

D = Decimal


@pytest.fixture(scope="module")
def ref():
    return load_reference_data(PROJECT_ROOT / "data" / "reporting_db")


@pytest.fixture(scope="module")
def rules():
    return load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")


@pytest.fixture
def drafts():
    raw = json.loads((PROJECT_ROOT / "data" / "draft_quotes.json").read_text(encoding="utf-8"))
    return raw["drafts"]


class FakeStock:
    """Stock lookup with scripted results; everything else is ok. Counts calls per part."""

    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def get_stock(self, part_number):
        self.calls.append(part_number)
        return self.results.get(part_number) or StockResult(part_number, STATUS_OK, (), {"DAL": 10})


STALE_FLAG = "stock reading older than 24h (as_of 2026-10-10T08:00:00-05:00)"

# What data/stock_fixture.json would return for the sample drafts.
FIXTURE_LIKE = {
    "RL120374": StockResult("RL120374", STATUS_NOT_FOUND, (FLAG_NOT_FOUND,)),
    "RL110322": StockResult("RL110322", STATUS_OUT_OF_STOCK, (FLAG_OUT_OF_STOCK,)),
    "RL107944": StockResult("RL107944", STATUS_STALE, (STALE_FLAG,)),
}


# --- duplicates --------------------------------------------------------------

def _d(did, rfq, lines, at):
    return {
        "draft_id": did, "rfq_id": rfq, "created_at": at,
        "lines": [{"line": i, "part_number": p, "quantity": q} for i, (p, q) in enumerate(lines, 1)],
    }


A_LINES = [("RL1", 3), ("RL2", 5)]


def test_duplicate_same_rfq_same_lines_within_window():
    got = find_duplicates(
        [_d("A", "R1", A_LINES, "2026-10-12T08:00:00-05:00"),
         _d("B", "R1", list(reversed(A_LINES)), "2026-10-13T08:00:00-05:00")],   # exactly 24h, order differs
        24,
    )
    assert got == {"A": None, "B": "A"}


@pytest.mark.parametrize(
    "rfq, lines, at",
    [
        ("R2", A_LINES, "2026-10-12T09:00:00-05:00"),                  # different rfq
        ("R1", [("RL1", 3), ("RL2", 6)], "2026-10-12T09:00:00-05:00"),  # different quantity
        ("R1", [("RL1", 3)], "2026-10-12T09:00:00-05:00"),              # missing line
        ("R1", A_LINES + [("RL3", 1)], "2026-10-12T09:00:00-05:00"),    # extra line
        ("R1", A_LINES, "2026-10-13T08:00:01-05:00"),                   # just over 24h
    ],
)
def test_not_duplicate(rfq, lines, at):
    got = find_duplicates(
        [_d("A", "R1", A_LINES, "2026-10-12T08:00:00-05:00"), _d("B", rfq, lines, at)], 24
    )
    assert got["B"] is None


def test_duplicate_window_comes_from_config():
    drafts = [_d("A", "R1", A_LINES, "2026-10-12T08:00:00-05:00"),
              _d("B", "R1", A_LINES, "2026-10-12T10:00:00-05:00")]
    assert find_duplicates(drafts, 24)["B"] == "A"
    assert find_duplicates(drafts, 1)["B"] is None


def test_duplicate_points_to_original():
    drafts = [_d(x, "R1", A_LINES, f"2026-10-12T0{h}:00:00-05:00") for x, h in (("A", 1), ("B", 2), ("C", 3))]
    assert find_duplicates(drafts, 24) == {"A": None, "B": "A", "C": "A"}


# --- pipeline ----------------------------------------------------------------

def test_sample_pipeline(ref, rules, drafts):
    stock = FakeStock(FIXTURE_LIKE)
    results = run_pipeline(drafts, ref, rules, stock)
    by_id = {r.draft_id: r for r in results}

    assert [r.draft_id for r in results] == [d["draft_id"] for d in drafts]

    dup = by_id["DQ-24110"]
    assert (dup.status, dup.duplicate_of) == (STATUS_DUPLICATE, "DQ-24102")
    assert dup.net_total is dup.effective_discount_pct is dup.approver_id is None
    assert dup.specialist_review_flags == ()

    assert {r.draft_id: (r.status, r.approver_id) for r in results if r.status != STATUS_DUPLICATE} == {
        "DQ-24101": ("specialist_only", None),
        "DQ-24102": ("approver_required", "U01"),
        "DQ-24103": ("approver_required", "U05"),
        "DQ-24104": ("approver_required", "U05"),
        "DQ-24105": ("specialist_only", None),
        "DQ-24106": ("approver_required", "U04"),
        "DQ-24107": ("approver_required", "U01"),
        "DQ-24108": ("specialist_only", None),
        "DQ-24109": ("approver_required", "U04"),
    }
    assert by_id["DQ-24107"].net_total == D("456.54")
    assert by_id["DQ-24107"].effective_discount_pct == D("15.38")

    flags = {r.draft_id: list(r.specialist_review_flags) for r in results if r.specialist_review_flags}
    assert flags == {
        "DQ-24103": [{"line": 3, "reason": FLAG_NOT_FOUND}],
        "DQ-24104": [{"line": 1, "reason": STALE_FLAG}],
        "DQ-24105": [{"line": 3, "reason": "extraction confidence 0.62 below minimum 0.85"}],
        "DQ-24107": [{"line": 1, "reason": "contract price expired; list price used"}],
        "DQ-24108": [{"line": 1, "reason": FLAG_OUT_OF_STOCK}],
        "DQ-24109": [
            {"line": 3, "reason": "extraction confidence 0.79 below minimum 0.85"},
            {"line": 6, "reason": STALE_FLAG},
        ],
    }


def test_each_distinct_part_looked_up_once_and_duplicates_skipped(ref, rules, drafts):
    stock = FakeStock()
    run_pipeline(drafts, ref, rules, stock)
    assert len(stock.calls) == len(set(stock.calls))
    non_dup_parts = {l["part_number"] for d in drafts if d["draft_id"] != "DQ-24110" for l in d["lines"]}
    assert set(stock.calls) == non_dup_parts


def test_stock_unavailable_is_whole_quote_flag(ref, rules, drafts):
    down = {p: StockResult(p, STATUS_UNAVAILABLE, (FLAG_UNAVAILABLE,)) for p in ("RL104165", "RL159429")}
    results = run_pipeline(drafts[:1], ref, rules, FakeStock(down))
    assert list(results[0].specialist_review_flags) == [
        {"line": None, "reason": "stock unavailable after retries: RL104165, RL159429"}
    ]


def test_old_export_is_whole_quote_flag(ref, rules, drafts):
    strict = dataclasses.replace(rules, export_max_age_hours=24)
    results = run_pipeline(drafts[:1], ref, strict, FakeStock())
    flags = list(results[0].specialist_review_flags)
    assert len(flags) == 1 and flags[0]["line"] is None
    assert flags[0]["reason"].startswith("reporting export older than 24h")


def test_to_json_keeps_two_decimals_and_nulls(ref, rules, drafts):
    text = to_json(run_pipeline(drafts, ref, rules, FakeStock(FIXTURE_LIKE)))
    data = json.loads(text)
    assert len(data) == 10
    assert list(data[0]) == [
        "draft_id", "status", "net_total", "effective_discount_pct",
        "approver_id", "specialist_review_flags", "duplicate_of",
    ]
    assert '"net_total": 2191.00' in text                # DQ-24104 keeps trailing zeros
    assert '"effective_discount_pct": 8.00' in text
    assert data[9] == {
        "draft_id": "DQ-24110", "status": "duplicate", "net_total": None,
        "effective_discount_pct": None, "approver_id": None,
        "specialist_review_flags": [], "duplicate_of": "DQ-24102",
    }

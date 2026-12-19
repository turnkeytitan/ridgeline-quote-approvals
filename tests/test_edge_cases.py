"""Boundary cases run through the real pricing -> routing pipeline (not hand-built quotes)."""

import json
from decimal import Decimal

import pytest

from app.config import PROJECT_ROOT, load_approval_rules
from app.pipeline import run_pipeline
from app.pricing import price_draft
from app.reference_data import load_reference_data
from app.routing import ROLE_REGIONAL_MANAGER, STATUS_APPROVER_REQUIRED, route_quote
from tests.test_pipeline import FakeStock


@pytest.fixture(scope="module")
def ref():
    return load_reference_data(PROJECT_ROOT / "data" / "reporting_db")


@pytest.fixture(scope="module")
def rules():
    return load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")


def draft(draft_id, discount, lines, customer_id="C1002", rfq_id=None):
    return {
        "draft_id": draft_id,
        "rfq_id": rfq_id or f"RFQ-{draft_id}",
        "customer_id": customer_id,
        "created_at": "2026-10-12T09:00:00-05:00",
        "prepared_by": "S01",
        "proposed_discount_pct": discount,
        "lines": [
            {"line": i, "part_number": p, "quantity": q, "extraction_confidence": c}
            for i, (p, q, c) in enumerate(lines, start=1)
        ],
    }


def test_exactly_25_percent_goes_to_regional_manager_not_vp(ref, rules):
    # C1002 (West, standard pricing): list prices only, so 25% proposed = 25.00% effective.
    d = draft("EDGE-25", 25, [("RL104165", 30, 0.97), ("RL134671", 8, 0.97)])
    priced = price_draft(d, ref, rules.current_time.date())
    assert priced.effective_discount_pct == Decimal("25.00")
    assert priced.effective_discount_pct == rules.manager_max_discount_pct

    decision = route_quote(priced, d["lines"], ref, rules)
    assert decision.status == STATUS_APPROVER_REQUIRED
    assert decision.required_role == ROLE_REGIONAL_MANAGER
    assert decision.approver_id == "U01"            # West regional manager
    assert decision.approver_id != "U05"            # not the VP


def test_exactly_25_percent_through_pipeline(ref, rules):
    d = draft("EDGE-25P", 25, [("RL104165", 30, 0.97)])
    (result,) = run_pipeline([d], ref, rules, FakeStock())
    assert result.effective_discount_pct == Decimal("25.00")
    assert (result.status, result.approver_id) == (STATUS_APPROVER_REQUIRED, "U01")


def test_confidence_exactly_085_is_not_flagged(ref, rules):
    assert rules.confidence_min == Decimal("0.85")
    d = draft("EDGE-085", 5, [("RL104165", 10, 0.85), ("RL134671", 8, 0.849)])
    (result,) = run_pipeline([d], ref, rules, FakeStock())
    assert list(result.specialist_review_flags) == [
        {"line": 2, "reason": "extraction confidence 0.849 below minimum 0.85"}
    ]
    assert not any(f["line"] == 1 for f in result.specialist_review_flags)

import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import MappingProxyType

import pytest

from app.config import PROJECT_ROOT, load_approval_rules
from app.pricing import PricedLine, PricedQuote, price_draft
from app.reference_data import Approver, load_reference_data
from app.routing import (
    ROLE_REGIONAL_MANAGER,
    ROLE_VP_SALES,
    STATUS_APPROVER_REQUIRED,
    STATUS_SPECIALIST_ONLY,
    resolve_available_approver,
    route_quote,
)
from app.stock_client import FLAG_OUT_OF_STOCK, STATUS_OUT_OF_STOCK, StockResult

D = Decimal
CENTRAL = timezone(timedelta(hours=-5))


@pytest.fixture(scope="module")
def ref():
    return load_reference_data(PROJECT_ROOT / "data" / "reporting_db")


@pytest.fixture(scope="module")
def rules():
    return load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")


@pytest.fixture(scope="module")
def drafts():
    raw = json.loads((PROJECT_ROOT / "data" / "draft_quotes.json").read_text(encoding="utf-8"))
    return {d["draft_id"]: d for d in raw["drafts"]}


def quote(customer_id, net, disc, confidences=(0.97,)):
    """A priced quote with chosen totals, plus matching draft lines."""
    lines = tuple(
        PricedLine(i, f"P{i}", D(1), D(1), D(1), "list", D("1.00"), D("1.00"), ())
        for i, _ in enumerate(confidences, start=1)
    )
    pq = PricedQuote("T", customer_id, date(2026, 10, 12), D(0), lines, D(net), D(net), D(disc))
    draft_lines = [{"line": i, "extraction_confidence": c} for i, c in enumerate(confidences, start=1)]
    return pq, draft_lines


def route(customer_id, net, disc, ref, rules, **kw):
    pq, lines = quote(customer_id, net, disc, **kw)
    return route_quote(pq, lines, ref, rules)


# --- one test per tier ------------------------------------------------------

def test_tier_specialist_only(ref, rules):
    r = route("C1002", "435.23", "8.00", ref, rules)
    assert r.status == STATUS_SPECIALIST_ONLY
    assert r.approver_id is None and r.required_role is None
    assert r.specialist_review_required is True


def test_tier_regional_manager(ref, rules):
    r = route("C1008", "132.46", "18.00", ref, rules)   # West
    assert r.status == STATUS_APPROVER_REQUIRED
    assert r.required_role == ROLE_REGIONAL_MANAGER
    assert r.approver_id == "U01" and r.customer_region == "West"
    assert r.specialist_review_required is True


def test_tier_vp(ref, rules):
    r = route("C1005", "2191.00", "30.00", ref, rules)
    assert r.status == STATUS_APPROVER_REQUIRED
    assert r.required_role == ROLE_VP_SALES
    assert r.approver_id == "U05"
    assert r.specialist_review_required is True


# --- boundaries -------------------------------------------------------------

@pytest.mark.parametrize(
    "net, disc, status, role",
    [
        ("100.00", "15.00", STATUS_SPECIALIST_ONLY, None),                     # exactly 15%
        ("100.00", "15.01", STATUS_APPROVER_REQUIRED, ROLE_REGIONAL_MANAGER),
        ("24999.99", "5.00", STATUS_SPECIALIST_ONLY, None),                    # just under net threshold
        ("25000.00", "5.00", STATUS_APPROVER_REQUIRED, ROLE_REGIONAL_MANAGER), # exactly the threshold
        ("100.00", "25.00", STATUS_APPROVER_REQUIRED, ROLE_REGIONAL_MANAGER),  # exactly 25%
        ("100.00", "25.01", STATUS_APPROVER_REQUIRED, ROLE_VP_SALES),
        ("99999.00", "30.00", STATUS_APPROVER_REQUIRED, ROLE_VP_SALES),        # VP wins over net rule
    ],
)
def test_boundaries(ref, rules, net, disc, status, role):
    r = route("C1002", net, disc, ref, rules)
    assert (r.status, r.required_role) == (status, role)


def test_limits_come_from_config(ref, rules):
    stricter = dataclasses.replace(
        rules,
        specialist_max_discount_pct=D("5"),
        manager_max_discount_pct=D("10"),
        manager_total_threshold=D("100"),
    )
    assert route("C1002", "50.00", "8.00", ref, stricter).required_role == ROLE_REGIONAL_MANAGER
    assert route("C1002", "50.00", "11.00", ref, stricter).required_role == ROLE_VP_SALES
    assert route("C1002", "100.00", "1.00", ref, stricter).status == STATUS_APPROVER_REQUIRED


# --- out of office ----------------------------------------------------------

def test_out_of_office_manager_routes_to_backup(ref, rules):
    # C1001 is Central; U02 is out 2026-10-12..16 -> backup U04.
    r = route("C1001", "47652.00", "5.00", ref, rules)
    assert r.primary_approver_id == "U02"
    assert r.approver_id == "U04"
    assert r.delegation_chain == ("U02", "U04")


def test_out_of_office_uses_config_date(ref, rules):
    later = dataclasses.replace(rules, current_time=datetime(2026, 10, 17, 9, 30, tzinfo=CENTRAL))
    r = route("C1001", "47652.00", "5.00", ref, later)
    assert r.approver_id == "U02" and r.delegation_chain == ("U02",)


def _with_approvers(ref, **changes):
    approvers = dict(ref.approvers)
    for aid, fields in changes.items():
        approvers[aid] = dataclasses.replace(approvers[aid], **fields)
    return dataclasses.replace(ref, approvers=MappingProxyType(approvers))


OUT = {"out_of_office_from": date(2026, 10, 1), "out_of_office_to": date(2026, 10, 31)}


def test_backup_chain_followed_when_backup_also_out(ref, rules):
    ref2 = _with_approvers(ref, U04=OUT)            # U02 out (data), U04 out -> U05
    r = route("C1001", "47652.00", "5.00", ref2, rules)
    assert r.approver_id == "U05"
    assert r.delegation_chain == ("U02", "U04", "U05")


def test_chain_with_nobody_available_flags_quote(ref, rules):
    ref2 = _with_approvers(ref, U04=OUT, U05=OUT)   # U05 has no backup
    r = route("C1001", "47652.00", "5.00", ref2, rules)
    assert r.approver_id is None
    assert r.delegation_chain == ("U02", "U04", "U05")
    assert any("out of office" in f for f in r.quote_flags)


def test_chain_cycle_terminates(ref, rules):
    ref2 = _with_approvers(ref, S01=OUT, S02=OUT, S03=OUT)  # S01 -> S02 -> S03 -> S01
    approver, chain = resolve_available_approver(ref2, "S01", rules)
    assert approver is None and chain == ("S01", "S02", "S03")


# --- line flags -------------------------------------------------------------

def test_low_confidence_flags_line(ref, rules):
    r = route("C1002", "100.00", "5.00", ref, rules, confidences=(0.97, 0.849, 0.85, 0.62))
    assert r.line_flags[1] == ()
    assert r.line_flags[2] == ("extraction confidence 0.849 below minimum 0.85",)
    assert r.line_flags[3] == ()                    # exactly the minimum is fine
    assert r.line_flags[4] == ("extraction confidence 0.62 below minimum 0.85",)
    assert r.needs_specialist_attention


def test_confidence_minimum_comes_from_config(ref, rules):
    looser = dataclasses.replace(rules, confidence_min=D("0.5"))
    r = route("C1002", "100.00", "5.00", ref, looser, confidences=(0.62,))
    assert r.line_flags[1] == ()


def test_pricing_and_stock_flags_carried_to_lines(ref, rules, drafts):
    d = drafts["DQ-24107"]
    pq = price_draft(d, ref, rules.current_time.date())
    stock = {"RL112676": StockResult("RL112676", STATUS_OUT_OF_STOCK, (FLAG_OUT_OF_STOCK,))}
    r = route_quote(pq, d["lines"], ref, rules, stock=stock)
    assert r.line_flags[1] == ("contract_expired",)
    assert r.line_flags[2] == (FLAG_OUT_OF_STOCK,)
    assert r.line_flags[3] == r.line_flags[4] == ()


def test_export_age_from_config(ref, rules):
    # exported 2026-10-11 02:00, now 2026-10-12 09:30 -> 31.5h: fresh under 36h.
    assert route("C1002", "100.00", "5.00", ref, rules).quote_flags == ()
    strict = dataclasses.replace(rules, export_max_age_hours=24)
    flags = route("C1002", "100.00", "5.00", ref, strict).quote_flags
    assert len(flags) == 1 and flags[0].startswith("reporting export older than 24h")


# --- the sample drafts end to end -------------------------------------------

def test_sample_drafts(ref, rules, drafts):
    today = rules.current_time.date()
    got = {}
    for d in drafts.values():
        r = route_quote(price_draft(d, ref, today), d["lines"], ref, rules)
        flagged = {n: f for n, f in r.line_flags.items() if f}
        got[d["draft_id"]] = (r.status, r.required_role, r.approver_id, sorted(flagged))

    S, A, M, V = STATUS_SPECIALIST_ONLY, STATUS_APPROVER_REQUIRED, ROLE_REGIONAL_MANAGER, ROLE_VP_SALES
    assert got == {
        "DQ-24101": (S, None, None, []),
        "DQ-24102": (A, M, "U01", []),          # 18%, West
        "DQ-24103": (A, V, "U05", []),          # 26.22%
        "DQ-24104": (A, V, "U05", []),          # 30%
        "DQ-24105": (S, None, None, [3]),       # line 3 confidence 0.62
        "DQ-24106": (A, M, "U04", []),          # net 47,652 Central; U02 out -> U04
        "DQ-24107": (A, M, "U01", [1]),         # 15.38% West; line 1 contract expired
        "DQ-24108": (S, None, None, []),
        "DQ-24109": (A, M, "U04", [3]),         # 18.36% Central -> U04; line 3 confidence 0.79
        "DQ-24110": (A, M, "U01", []),
    }

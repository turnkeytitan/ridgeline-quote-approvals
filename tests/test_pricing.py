import json
from decimal import Decimal

import pytest

from app.config import PROJECT_ROOT, load_approval_rules
from app.pricing import (
    FLAG_CONTRACT_EXPIRED,
    FLAG_UNKNOWN_PART,
    SOURCE_CONTRACT,
    SOURCE_LIST,
    SOURCE_UNKNOWN,
    price_draft,
)
from app.reference_data import load_reference_data

D = Decimal


@pytest.fixture(scope="module")
def ref():
    return load_reference_data(PROJECT_ROOT / "data" / "reporting_db")


@pytest.fixture(scope="module")
def today():
    rules = load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")
    return rules.current_time.date()


@pytest.fixture(scope="module")
def drafts():
    raw = json.loads((PROJECT_ROOT / "data" / "draft_quotes.json").read_text(encoding="utf-8"))
    return {d["draft_id"]: d for d in raw["drafts"]}


def test_pricing_date_comes_from_rules(today):
    assert str(today) == "2026-10-12"


def test_list_prices_only(ref, today, drafts):
    # C1002 is a standard customer: every line at list price, 8% discount.
    q = price_draft(drafts["DQ-24101"], ref, today)
    assert [l.price_source for l in q.lines] == [SOURCE_LIST] * 3
    assert [l.unit_price for l in q.lines] == [D("9.30"), D("12.76"), D("46.00")]
    # 279.00*0.92=256.68, 102.08*0.92=93.9136, 92.00*0.92=84.64
    assert [l.line_net for l in q.lines] == [D("256.68"), D("93.91"), D("84.64")]
    assert q.list_total == D("473.08")
    assert q.net_total == D("435.23")
    assert q.effective_discount_pct == D("8.00")
    assert all(l.flags == () for l in q.lines)


def test_expired_contract_uses_list_and_flags(ref, today, drafts):
    # C1003 / RL171482 contract 6.89 ended 2025-12-31 -> list 8.40 + flag.
    q = price_draft(drafts["DQ-24107"], ref, today)
    expired = q.lines[0]
    assert expired.part_number == "RL171482"
    assert expired.price_source == SOURCE_LIST
    assert expired.unit_price == D("8.40")
    assert expired.flags == (FLAG_CONTRACT_EXPIRED,)
    assert expired.line_net == D("147.84")          # 8.40 * 20 * 0.88

    # Valid contract on the same draft: RL159429 at 39.10 instead of list 46.00.
    contract = q.lines[2]
    assert contract.price_source == SOURCE_CONTRACT
    assert contract.unit_price == D("39.10")
    assert contract.flags == ()
    assert contract.line_net == D("103.22")         # 39.10 * 3 * 0.88 = 103.224

    assert [l.line_net for l in q.lines] == [D("147.84"), D("105.95"), D("103.22"), D("99.53")]
    assert q.net_total == D("456.54")
    assert q.list_total == D("539.50")
    # 1 - 456.54/539.50 = 15.377...% -> contract price pushes it over 12%
    assert q.effective_discount_pct == D("15.38")


def test_only_expired_line_is_flagged_across_all_drafts(ref, today, drafts):
    flagged = [
        (q.draft_id, l.part_number, l.flags)
        for q in (price_draft(d, ref, today) for d in drafts.values())
        for l in q.lines
        if l.flags
    ]
    assert flagged == [("DQ-24107", "RL171482", (FLAG_CONTRACT_EXPIRED,))]


def test_unknown_part_flagged_and_zero(ref, today):
    draft = {
        "draft_id": "T-1",
        "customer_id": "C1002",
        "proposed_discount_pct": 10,
        "lines": [
            {"line": 1, "part_number": "RL104165", "quantity": 10},
            {"line": 2, "part_number": "NOPE-999", "quantity": 5},
        ],
    }
    q = price_draft(draft, ref, today)
    unknown = q.lines[1]
    assert unknown.price_source == SOURCE_UNKNOWN
    assert unknown.flags == (FLAG_UNKNOWN_PART,)
    assert unknown.unit_price == unknown.line_net == unknown.line_list_total == D("0.00")
    assert q.net_total == D("83.70")    # 9.30 * 10 * 0.90
    assert q.list_total == D("93.00")
    assert q.effective_discount_pct == D("10.00")


def test_empty_list_total_gives_zero_discount(ref, today):
    draft = {
        "draft_id": "T-2",
        "customer_id": "C1002",
        "proposed_discount_pct": 10,
        "lines": [{"line": 1, "part_number": "NOPE", "quantity": 1}],
    }
    q = price_draft(draft, ref, today)
    assert q.net_total == q.list_total == D("0.00")
    assert q.effective_discount_pct == D("0.00")


def test_contract_valid_window_is_inclusive(ref, drafts):
    from datetime import date

    # On 2025-12-31 the old C1003/RL171482 contract is still valid.
    q = price_draft(drafts["DQ-24107"], ref, date(2025, 12, 31))
    assert q.lines[0].price_source == SOURCE_CONTRACT
    assert q.lines[0].unit_price == D("6.89")
    assert q.lines[0].flags == ()


def test_results_are_decimal_with_two_places(ref, today, drafts):
    for d in drafts.values():
        q = price_draft(d, ref, today)
        for v in (q.net_total, q.list_total, q.effective_discount_pct):
            assert isinstance(v, Decimal) and v.as_tuple().exponent == -2

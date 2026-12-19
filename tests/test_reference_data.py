import dataclasses
import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, load_approval_rules
from app.reference_data import Approver, is_out_of_office, load_reference_data

REPORTING_DB = PROJECT_ROOT / "data" / "reporting_db"


@pytest.fixture(scope="module")
def ref():
    return load_reference_data(REPORTING_DB)


def test_loads_all_tables(ref):
    assert len(ref.products) == 200
    assert len(ref.customers) == 10
    assert len(ref.approvers) == 8
    assert len(ref.contract_prices) == 128


def test_parses_types(ref):
    p = ref.products["RL171482"]
    assert p.list_price == Decimal("8.40")
    assert p.status == "active" and p.replaced_by is None

    assert ref.customers["C1001"].region == "Central"

    cps = ref.contract_prices_for("C1003", "RL171482")
    assert len(cps) == 1
    assert cps[0].contract_price == Decimal("6.89")
    assert cps[0].valid_to == date(2025, 12, 31)
    assert not cps[0].is_valid_on(date(2026, 10, 12))

    vp = ref.approvers["U05"]
    assert vp.role == "vp_sales" and vp.backup_approver_id is None


def test_export_metadata(ref):
    meta = ref.export_metadata
    assert meta.exported_at == datetime(2026, 10, 11, 2, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert "products.csv" in meta.tables


@pytest.mark.parametrize(
    "approver_id, day, expected",
    [
        ("U02", date(2026, 10, 11), False),  # day before
        ("U02", date(2026, 10, 12), True),   # first day (inclusive)
        ("U02", date(2026, 10, 16), True),   # last day (inclusive)
        ("U02", date(2026, 10, 17), False),  # day after
        ("U01", date(2026, 10, 12), False),  # no out-of-office set
    ],
)
def test_is_approver_out_of_office(ref, approver_id, day, expected):
    assert ref.is_approver_out_of_office(approver_id, day) is expected


def test_out_of_office_open_ended():
    a = Approver("X", "X", "regional_manager", "West", None, date(2026, 10, 1), None)
    assert is_out_of_office(a, date(2027, 1, 1))
    assert not is_out_of_office(a, date(2026, 9, 30))


def test_unknown_approver_raises(ref):
    with pytest.raises(KeyError):
        ref.is_approver_out_of_office("NOPE", date(2026, 10, 12))


def test_data_is_read_only(ref):
    with pytest.raises(TypeError):
        ref.products["RL171482"] = None  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.products["RL171482"].list_price = Decimal("0")  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.export_metadata = None  # type: ignore[misc]


def test_loader_does_not_modify_files():
    def snapshot(folder: Path):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}

    before = snapshot(REPORTING_DB)
    load_reference_data(REPORTING_DB)
    assert snapshot(REPORTING_DB) == before


def test_approval_rules_load():
    rules = load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")
    assert rules.specialist_max_discount_pct == Decimal("15")
    assert rules.manager_max_discount_pct == Decimal("25")
    assert rules.manager_total_threshold == Decimal("25000")
    assert rules.confidence_min == Decimal("0.85")
    assert (rules.stock_max_age_hours, rules.export_max_age_hours, rules.duplicate_window_hours) == (24, 36, 24)
    assert rules.current_time == datetime(2026, 10, 12, 9, 30, tzinfo=timezone(timedelta(hours=-5)))

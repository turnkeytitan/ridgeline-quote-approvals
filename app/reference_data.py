"""Read-only access to the reporting database export (CSVs + export_metadata.json).

Files are only ever opened for reading, and every loaded record and lookup
table is immutable, so nothing in the service can change reference data.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class Product:
    part_number: str
    description: str
    category: str
    unit: str
    list_price: Decimal
    status: str
    replaced_by: str | None
    primary_warehouse: str


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@dataclass(frozen=True)
class ContractPrice:
    customer_id: str
    part_number: str
    contract_price: Decimal
    valid_from: date
    valid_to: date

    def is_valid_on(self, day: date) -> bool:
        return self.valid_from <= day <= self.valid_to


@dataclass(frozen=True)
class Approver:
    approver_id: str
    name: str
    role: str
    region: str
    backup_approver_id: str | None
    out_of_office_from: date | None
    out_of_office_to: date | None


@dataclass(frozen=True)
class ExportMetadata:
    source: str
    exported_at: datetime
    tables: tuple[str, ...]
    note: str


def _opt(value: str) -> str | None:
    value = value.strip()
    return value or None


def _opt_date(value: str) -> date | None:
    value = value.strip()
    return date.fromisoformat(value) if value else None


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def is_out_of_office(approver: Approver, on: date) -> bool:
    """True if the approver is out of office on the given date (inclusive range).

    An open-ended range (only one side set) is treated as unbounded on the missing side.
    """
    start, end = approver.out_of_office_from, approver.out_of_office_to
    if start is None and end is None:
        return False
    return (start is None or start <= on) and (end is None or on <= end)


@dataclass(frozen=True)
class ReferenceData:
    products: Mapping[str, Product]
    customers: Mapping[str, Customer]
    approvers: Mapping[str, Approver]
    contract_prices: tuple[ContractPrice, ...]
    export_metadata: ExportMetadata

    def contract_prices_for(self, customer_id: str, part_number: str) -> tuple[ContractPrice, ...]:
        return tuple(
            cp
            for cp in self.contract_prices
            if cp.customer_id == customer_id and cp.part_number == part_number
        )

    def is_approver_out_of_office(self, approver_id: str, on: date) -> bool:
        """Raises KeyError for an unknown approver_id."""
        return is_out_of_office(self.approvers[approver_id], on)


def load_reference_data(folder: Path) -> ReferenceData:
    folder = Path(folder)

    products = {
        r["part_number"]: Product(
            part_number=r["part_number"],
            description=r["description"],
            category=r["category"],
            unit=r["unit"],
            list_price=Decimal(r["list_price"]),
            status=r["status"],
            replaced_by=_opt(r["replaced_by"]),
            primary_warehouse=r["primary_warehouse"],
        )
        for r in _read_csv(folder / "products.csv")
    }
    customers = {
        r["customer_id"]: Customer(
            customer_id=r["customer_id"],
            name=r["name"],
            region=r["region"],
            pricing_tier=r["pricing_tier"],
        )
        for r in _read_csv(folder / "customers.csv")
    }
    approvers = {
        r["approver_id"]: Approver(
            approver_id=r["approver_id"],
            name=r["name"],
            role=r["role"],
            region=r["region"],
            backup_approver_id=_opt(r["backup_approver_id"]),
            out_of_office_from=_opt_date(r["out_of_office_from"]),
            out_of_office_to=_opt_date(r["out_of_office_to"]),
        )
        for r in _read_csv(folder / "approvers.csv")
    }
    contract_prices = tuple(
        ContractPrice(
            customer_id=r["customer_id"],
            part_number=r["part_number"],
            contract_price=Decimal(r["contract_price"]),
            valid_from=date.fromisoformat(r["valid_from"]),
            valid_to=date.fromisoformat(r["valid_to"]),
        )
        for r in _read_csv(folder / "contract_prices.csv")
    )

    with (folder / "export_metadata.json").open("r", encoding="utf-8") as f:
        meta = json.load(f)
    exported_at = datetime.fromisoformat(meta["exported_at"])
    if exported_at.tzinfo is None:
        raise ValueError("export_metadata.exported_at must include a UTC offset")
    export_metadata = ExportMetadata(
        source=meta.get("source", ""),
        exported_at=exported_at,
        tables=tuple(meta.get("tables", ())),
        note=meta.get("note", ""),
    )

    return ReferenceData(
        products=MappingProxyType(products),
        customers=MappingProxyType(customers),
        approvers=MappingProxyType(approvers),
        contract_prices=contract_prices,
        export_metadata=export_metadata,
    )

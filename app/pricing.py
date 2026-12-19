"""Pricing engine: prices a draft quote from the reporting database.

Per line:
- contract price if one exists for (customer, part) and is valid on the pricing date;
- otherwise the list price; if a contract exists but has expired, the line is flagged;
- a part missing from products is flagged and priced at 0.
The draft's proposed_discount_pct is applied on top of each line price.

Effective discount = 1 - (net total / total at list price), as a percentage.
All money is Decimal, rounded to 2 decimals (half up).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping

from app.reference_data import ReferenceData

CENT = Decimal("0.01")
HUNDRED = Decimal("100")

FLAG_CONTRACT_EXPIRED = "contract_expired"
FLAG_UNKNOWN_PART = "unknown_part"

SOURCE_CONTRACT = "contract"
SOURCE_LIST = "list"
SOURCE_UNKNOWN = "unknown"


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class PricedLine:
    line: int
    part_number: str
    quantity: Decimal
    unit_price: Decimal        # contract or list price before discount
    list_price: Decimal        # list unit price (0 if unknown part)
    price_source: str          # contract | list | unknown
    line_net: Decimal          # unit_price * quantity * (1 - discount), 2 decimals
    line_list_total: Decimal   # list_price * quantity, 2 decimals
    flags: tuple[str, ...]


@dataclass(frozen=True)
class PricedQuote:
    draft_id: str
    customer_id: str
    pricing_date: date
    discount_pct: Decimal
    lines: tuple[PricedLine, ...]
    net_total: Decimal
    list_total: Decimal
    effective_discount_pct: Decimal


def price_line(
    ref: ReferenceData,
    customer_id: str,
    part_number: str,
    quantity: Decimal,
    discount_pct: Decimal,
    pricing_date: date,
    line_no: int,
) -> PricedLine:
    flags: list[str] = []
    product = ref.products.get(part_number)

    if product is None:
        list_price = unit_price = Decimal("0")
        source = SOURCE_UNKNOWN
        flags.append(FLAG_UNKNOWN_PART)
    else:
        list_price = product.list_price
        contracts = ref.contract_prices_for(customer_id, part_number)
        valid = [c for c in contracts if c.is_valid_on(pricing_date)]
        if valid:
            # If several overlap, take the one that started most recently.
            unit_price = max(valid, key=lambda c: c.valid_from).contract_price
            source = SOURCE_CONTRACT
        else:
            unit_price = list_price
            source = SOURCE_LIST
            if any(c.valid_to < pricing_date for c in contracts):
                flags.append(FLAG_CONTRACT_EXPIRED)

    factor = 1 - discount_pct / HUNDRED
    return PricedLine(
        line=line_no,
        part_number=part_number,
        quantity=quantity,
        unit_price=unit_price,
        list_price=list_price,
        price_source=source,
        line_net=money(unit_price * quantity * factor),
        line_list_total=money(list_price * quantity),
        flags=tuple(flags),
    )


def price_draft(draft: Mapping[str, Any], ref: ReferenceData, pricing_date: date) -> PricedQuote:
    """Price one draft (a dict as in data/draft_quotes.json)."""
    customer_id = draft["customer_id"]
    discount_pct = Decimal(str(draft.get("proposed_discount_pct", 0)))

    lines = tuple(
        price_line(
            ref,
            customer_id,
            raw["part_number"],
            Decimal(str(raw["quantity"])),
            discount_pct,
            pricing_date,
            int(raw.get("line", i)),
        )
        for i, raw in enumerate(draft["lines"], start=1)
    )

    net_total = money(sum((l.line_net for l in lines), Decimal("0")))
    list_total = money(sum((l.line_list_total for l in lines), Decimal("0")))
    if list_total == 0:
        effective = Decimal("0.00")
    else:
        effective = money((1 - net_total / list_total) * HUNDRED)

    return PricedQuote(
        draft_id=draft["draft_id"],
        customer_id=customer_id,
        pricing_date=pricing_date,
        discount_pct=discount_pct,
        lines=lines,
        net_total=net_total,
        list_total=list_total,
        effective_discount_pct=effective,
    )

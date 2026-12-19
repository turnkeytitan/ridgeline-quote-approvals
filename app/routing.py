"""Approval routing for a priced quote.

Every limit comes from config/approval_rules.json (ApprovalRules); none are hard-coded here.

Every quote goes to a quote specialist first. After that:
- effective discount <= specialist_max_discount_pct AND net < manager_total_threshold
      -> specialist_only (approver_id None)
- effective discount > manager_max_discount_pct
      -> approver_required, VP of Sales
- otherwise (discount over the specialist limit up to the manager limit, or net >= threshold)
      -> approver_required, regional manager for the customer's region
If the chosen approver is out of office on the rules' current date, the backup_approver_id
chain is followed until someone is in.

Line flags gathered for the specialist: pricing flags, extraction_confidence below
confidence_min, and (when stock results are given) stock flags. A reporting export older
than export_max_age_hours adds a quote-level flag.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Mapping

from app.config import ApprovalRules
from app.pricing import PricedQuote
from app.reference_data import ReferenceData
from app.stock_client import StockResult

STATUS_SPECIALIST_ONLY = "specialist_only"
STATUS_APPROVER_REQUIRED = "approver_required"

ROLE_REGIONAL_MANAGER = "regional_manager"
ROLE_VP_SALES = "vp_sales"

FLAG_LOW_CONFIDENCE = "extraction confidence {conf} below minimum {min}"
FLAG_MISSING_CONFIDENCE = "extraction confidence missing"
FLAG_EXPORT_STALE = "reporting export older than {hours}h (exported_at {at})"
FLAG_UNKNOWN_CUSTOMER = "customer {cid} not found in reporting database"
FLAG_NO_APPROVER_FOR_ROLE = "no {role} found for region {region}"
FLAG_NO_AVAILABLE_APPROVER = "every approver in the backup chain from {start} is out of office"


@dataclass(frozen=True)
class RoutingDecision:
    draft_id: str
    status: str                          # specialist_only | approver_required
    specialist_review_required: bool     # always True: a specialist signs off every quote
    required_role: str | None            # regional_manager | vp_sales | None
    approver_id: str | None              # who must approve after the specialist (after OOO backups)
    primary_approver_id: str | None      # who it would be if nobody were out of office
    delegation_chain: tuple[str, ...]    # primary -> ... -> approver_id, out-of-office skips included
    customer_region: str | None
    net_total: Decimal
    effective_discount_pct: Decimal
    line_flags: Mapping[int, tuple[str, ...]]
    quote_flags: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def needs_specialist_attention(self) -> bool:
        return bool(self.quote_flags) or any(self.line_flags.values())


def resolve_available_approver(
    ref: ReferenceData, start_id: str, rules: ApprovalRules
) -> tuple[str | None, tuple[str, ...]]:
    """Follow backup_approver_id from start_id while the approver is out of office.

    Returns (available approver or None, chain of ids visited).
    """
    today = rules.current_time.date()
    chain: list[str] = []
    current: str | None = start_id
    while current is not None and current not in chain:
        chain.append(current)
        approver = ref.approvers.get(current)
        if approver is None:
            return None, tuple(chain)
        if not ref.is_approver_out_of_office(current, today):
            return current, tuple(chain)
        current = approver.backup_approver_id
    return None, tuple(chain)


def _line_flags(
    priced: PricedQuote,
    draft_lines: Iterable[Mapping[str, Any]],
    rules: ApprovalRules,
    stock: Mapping[str, StockResult] | None,
) -> dict[int, tuple[str, ...]]:
    confidence = {int(l["line"]): l.get("extraction_confidence") for l in draft_lines}
    out: dict[int, tuple[str, ...]] = {}
    for pl in priced.lines:
        flags = list(pl.flags)
        conf = confidence.get(pl.line)
        if conf is None:
            flags.append(FLAG_MISSING_CONFIDENCE)
        elif Decimal(str(conf)) < rules.confidence_min:
            flags.append(FLAG_LOW_CONFIDENCE.format(conf=conf, min=rules.confidence_min))
        if stock is not None and pl.part_number in stock:
            flags.extend(stock[pl.part_number].flags)
        out[pl.line] = tuple(flags)
    return out


def route_quote(
    priced: PricedQuote,
    draft_lines: Iterable[Mapping[str, Any]],
    ref: ReferenceData,
    rules: ApprovalRules,
    stock: Mapping[str, StockResult] | None = None,
) -> RoutingDecision:
    quote_flags: list[str] = []
    reasons: list[str] = []

    export_age = rules.current_time - ref.export_metadata.exported_at
    if export_age.total_seconds() > rules.export_max_age_hours * 3600:
        quote_flags.append(
            FLAG_EXPORT_STALE.format(
                hours=rules.export_max_age_hours, at=ref.export_metadata.exported_at.isoformat()
            )
        )

    customer = ref.customers.get(priced.customer_id)
    region = customer.region if customer else None
    if customer is None:
        quote_flags.append(FLAG_UNKNOWN_CUSTOMER.format(cid=priced.customer_id))

    disc, net = priced.effective_discount_pct, priced.net_total
    if disc > rules.manager_max_discount_pct:
        status, role = STATUS_APPROVER_REQUIRED, ROLE_VP_SALES
        reasons.append(f"effective discount {disc}% > {rules.manager_max_discount_pct}%")
    elif disc > rules.specialist_max_discount_pct or net >= rules.manager_total_threshold:
        status, role = STATUS_APPROVER_REQUIRED, ROLE_REGIONAL_MANAGER
        if disc > rules.specialist_max_discount_pct:
            reasons.append(f"effective discount {disc}% > {rules.specialist_max_discount_pct}%")
        if net >= rules.manager_total_threshold:
            reasons.append(f"net total {net} >= {rules.manager_total_threshold}")
    else:
        status, role = STATUS_SPECIALIST_ONLY, None
        reasons.append(
            f"effective discount {disc}% <= {rules.specialist_max_discount_pct}% "
            f"and net total {net} < {rules.manager_total_threshold}"
        )

    primary = approver_id = None
    chain: tuple[str, ...] = ()
    if role is not None:
        candidates = sorted(
            a.approver_id
            for a in ref.approvers.values()
            if a.role == role and (role == ROLE_VP_SALES or a.region == region)
        )
        if not candidates:
            quote_flags.append(FLAG_NO_APPROVER_FOR_ROLE.format(role=role, region=region))
        else:
            primary = candidates[0]
            approver_id, chain = resolve_available_approver(ref, primary, rules)
            if approver_id is None:
                quote_flags.append(FLAG_NO_AVAILABLE_APPROVER.format(start=primary))
            elif approver_id != primary:
                reasons.append(f"{primary} out of office; routed to backup {approver_id}")

    return RoutingDecision(
        draft_id=priced.draft_id,
        status=status,
        specialist_review_required=True,
        required_role=role,
        approver_id=approver_id,
        primary_approver_id=primary,
        delegation_chain=chain,
        customer_region=region,
        net_total=net,
        effective_discount_pct=disc,
        line_flags=_line_flags(priced, draft_lines, rules, stock),
        quote_flags=tuple(quote_flags),
        reasons=tuple(reasons),
    )

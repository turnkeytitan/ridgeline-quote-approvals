"""End-to-end pipeline: drafts -> duplicates -> pricing -> stock -> routing -> results.

Run the sample (start data/mock_stock_api.py first):
    python -m app.pipeline [--out outputs/routing_results.json]
Writes the JSON results and stores them in the SQLite DB at DATABASE_PATH.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol

from app.config import PROJECT_ROOT, ApprovalRules, load_approval_rules, load_settings
from app.duplicates import find_duplicates
from app.pricing import FLAG_CONTRACT_EXPIRED, FLAG_UNKNOWN_PART, price_draft
from app.reference_data import ReferenceData, load_reference_data
from app.routing import route_quote
from app.stock_client import STATUS_UNAVAILABLE, StockClient, StockResult

STATUS_DUPLICATE = "duplicate"
DEFAULT_OUTPUT_PATH = PROJECT_ROOT / "outputs" / "routing_results.json"

PRICING_FLAG_TEXT = {
    FLAG_CONTRACT_EXPIRED: "contract price expired; list price used",
    FLAG_UNKNOWN_PART: "part not found in products; priced at 0",
}


class StockLookup(Protocol):
    def get_stock(self, part_number: str) -> StockResult: ...


@dataclass(frozen=True)
class DraftResult:
    draft_id: str
    status: str                                  # duplicate | specialist_only | approver_required
    net_total: Decimal | None
    effective_discount_pct: Decimal | None
    approver_id: str | None
    specialist_review_flags: tuple[dict, ...]    # {"line": int | None, "reason": str}
    duplicate_of: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id,
            "status": self.status,
            "net_total": self.net_total,
            "effective_discount_pct": self.effective_discount_pct,
            "approver_id": self.approver_id,
            "specialist_review_flags": [dict(f) for f in self.specialist_review_flags],
            "duplicate_of": self.duplicate_of,
        }


def run_pipeline(
    drafts: Iterable[Mapping[str, Any]],
    ref: ReferenceData,
    rules: ApprovalRules,
    stock: StockLookup,
) -> list[DraftResult]:
    drafts = list(drafts)
    duplicate_of = find_duplicates(drafts, rules.duplicate_window_hours)
    today = rules.current_time.date()
    stock_cache: dict[str, StockResult] = {}   # each distinct part is looked up once per run
    results: list[DraftResult] = []

    for d in drafts:
        dup = duplicate_of[d["draft_id"]]
        if dup is not None:
            results.append(DraftResult(d["draft_id"], STATUS_DUPLICATE, None, None, None, (), dup))
            continue

        priced = price_draft(d, ref, today)
        for pl in priced.lines:
            if pl.part_number not in stock_cache:
                stock_cache[pl.part_number] = stock.get_stock(pl.part_number)
        draft_stock = {pl.part_number: stock_cache[pl.part_number] for pl in priced.lines}

        # Unavailable stock is a whole-quote issue (line None); other stock flags stay on the line.
        unavailable = sorted(p for p, s in draft_stock.items() if s.status == STATUS_UNAVAILABLE)
        line_stock = {p: s for p, s in draft_stock.items() if s.status != STATUS_UNAVAILABLE}

        decision = route_quote(priced, d["lines"], ref, rules, stock=line_stock)

        flags: list[dict] = [{"line": None, "reason": f} for f in decision.quote_flags]
        if unavailable:
            flags.append(
                {"line": None, "reason": f"stock unavailable after retries: {', '.join(unavailable)}"}
            )
        for line_no in sorted(decision.line_flags):
            for f in decision.line_flags[line_no]:
                flags.append({"line": line_no, "reason": PRICING_FLAG_TEXT.get(f, f)})

        results.append(
            DraftResult(
                draft_id=d["draft_id"],
                status=decision.status,
                net_total=priced.net_total,
                effective_discount_pct=priced.effective_discount_pct,
                approver_id=decision.approver_id,
                specialist_review_flags=tuple(flags),
                duplicate_of=None,
            )
        )
    return results


_DEC = "__DECIMAL__"


def dumps_two_decimals(obj: Any, indent: int | None = 2) -> str:
    """json.dumps, but Decimals are written as numbers that keep 2 decimals (e.g. 2191.00)."""

    def default(o):
        if isinstance(o, Decimal):
            return f"{_DEC}{o.quantize(Decimal('0.01'))}{_DEC}"
        raise TypeError(f"not JSON serializable: {type(o).__name__}")

    text = json.dumps(obj, indent=indent, default=default)
    return re.sub(rf'"{_DEC}(-?\d+\.\d+){_DEC}"', r"\1", text)


def to_json(results: Iterable[DraftResult]) -> str:
    return dumps_two_decimals([r.to_dict() for r in results])


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Price and route the draft quotes.")
    parser.add_argument("--out", default=str(DEFAULT_OUTPUT_PATH))
    args = parser.parse_args(argv)

    settings = load_settings()
    rules = load_approval_rules(settings.approval_rules_path)
    ref = load_reference_data(settings.reporting_db_path)
    drafts = json.loads(Path(settings.drafts_path).read_text(encoding="utf-8"))["drafts"]

    with StockClient.from_settings(settings, rules) as stock:
        results = run_pipeline(drafts, ref, rules, stock)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(to_json(results) + "\n", encoding="utf-8")
    print(f"Wrote {len(results)} results to {out}")

    from app.db import connect, save_pipeline_results  # local import: app.db imports this module

    conn = connect(settings.database_path)
    try:
        counts = save_pipeline_results(conn, results, rules.current_time)
    finally:
        conn.close()
    print(f"Stored in {settings.database_path}: {counts}")


if __name__ == "__main__":
    main()

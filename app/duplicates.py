"""Duplicate draft detection.

A draft is a duplicate of an earlier one when both have the same rfq_id, the same lines
(same part numbers with the same quantities, order ignored) and created_at times no more
than duplicate_window_hours apart (from config/approval_rules.json).
Drafts are compared only against earlier originals, so duplicate_of always names the
draft that got (or will get) the approval request.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable, Mapping


def line_signature(draft: Mapping[str, Any]) -> Counter:
    """Multiset of (part_number, quantity); line numbers and order do not matter."""
    return Counter(
        (str(l["part_number"]).strip().upper(), Decimal(str(l["quantity"])).normalize())
        for l in draft["lines"]
    )


def _created_at(draft: Mapping[str, Any]) -> datetime:
    ts = datetime.fromisoformat(draft["created_at"])
    if ts.tzinfo is None:
        raise ValueError(f"{draft.get('draft_id')}: created_at must include a UTC offset")
    return ts


def find_duplicates(drafts: Iterable[Mapping[str, Any]], window_hours: int) -> dict[str, str | None]:
    """Map every draft_id (in input order) to the draft_id it duplicates, or None."""
    window = timedelta(hours=window_hours)
    originals: list[tuple[str, str, Counter, datetime]] = []
    result: dict[str, str | None] = {}
    for d in drafts:
        rfq, sig, ts = d["rfq_id"], line_signature(d), _created_at(d)
        match = next(
            (
                did
                for did, o_rfq, o_sig, o_ts in originals
                if o_rfq == rfq and o_sig == sig and abs(ts - o_ts) <= window
            ),
            None,
        )
        result[d["draft_id"]] = match
        if match is None:
            originals.append((d["draft_id"], rfq, sig, ts))
    return result

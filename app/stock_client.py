"""Client for the Ridgeline stock API (read-only), see data/stock_api.md.

GET {STOCK_API_URL}/v1/stock/{part_number}
  200 -> {"part_number", "warehouses": {code: qty}, "as_of": ISO 8601}
  404 -> part not found
  503 -> temporarily unavailable

503s, timeouts and connection errors are retried with exponential backoff
(base_delay * 2**n). When retries run out the client returns status
"unavailable" instead of raising, so callers can route the line to a specialist.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Mapping
from urllib.parse import quote

import httpx

from app.config import ApprovalRules, Settings

STATUS_OK = "ok"
STATUS_NOT_FOUND = "not_found"
STATUS_OUT_OF_STOCK = "out_of_stock"
STATUS_STALE = "stale"
STATUS_UNAVAILABLE = "unavailable"

FLAG_NOT_FOUND = "part not found in stock API"
FLAG_OUT_OF_STOCK = "out of stock in all warehouses"
FLAG_STALE = "stock reading older than {hours}h (as_of {as_of})"
FLAG_UNAVAILABLE = "stock unavailable after retries"
FLAG_BAD_RESPONSE = "stock API returned an unexpected response ({detail})"


@dataclass(frozen=True)
class StockResult:
    part_number: str
    status: str                      # ok | not_found | out_of_stock | stale | unavailable
    flags: tuple[str, ...] = ()      # human-readable reasons; empty when status is ok
    warehouses: Mapping[str, int] = field(default_factory=dict)
    as_of: datetime | None = None
    attempts: int = 0

    @property
    def total_qty(self) -> int:
        return sum(self.warehouses.values())


class StockClient:
    def __init__(
        self,
        base_url: str,
        *,
        now: datetime,
        max_age_hours: int,
        timeout: float = 2.0,
        retries: int = 3,
        base_delay: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if now.tzinfo is None:
            raise ValueError("now must include a UTC offset")
        self.base_url = base_url.rstrip("/")
        self.now = now
        self.max_age = timedelta(hours=max_age_hours)
        self.max_age_hours = max_age_hours
        self.retries = max(0, retries)
        self.base_delay = max(0.0, base_delay)
        self._sleep = sleep
        self._http = httpx.Client(timeout=timeout, transport=transport)

    @classmethod
    def from_settings(cls, settings: Settings, rules: ApprovalRules, **overrides) -> "StockClient":
        kwargs = dict(
            now=rules.current_time,
            max_age_hours=rules.stock_max_age_hours,
            timeout=settings.stock_api_timeout_seconds,
            retries=settings.stock_api_retries,
            base_delay=settings.stock_api_backoff_base_seconds,
        )
        kwargs.update(overrides)
        return cls(settings.stock_api_url, **kwargs)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "StockClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def get_stock(self, part_number: str) -> StockResult:
        url = f"{self.base_url}/v1/stock/{quote(part_number, safe='')}"
        attempts = 0
        for attempt in range(self.retries + 1):
            if attempt:
                self._sleep(self.base_delay * (2 ** (attempt - 1)))
            attempts += 1
            try:
                resp = self._http.get(url)
            except (httpx.TimeoutException, httpx.TransportError):
                continue
            if resp.status_code == 503:
                continue
            return self._interpret(part_number, resp, attempts)

        return StockResult(part_number, STATUS_UNAVAILABLE, (FLAG_UNAVAILABLE,), attempts=attempts)

    def _interpret(self, part_number: str, resp: httpx.Response, attempts: int) -> StockResult:
        if resp.status_code == 404:
            return StockResult(part_number, STATUS_NOT_FOUND, (FLAG_NOT_FOUND,), attempts=attempts)
        if resp.status_code != 200:
            return StockResult(
                part_number,
                STATUS_UNAVAILABLE,
                (FLAG_BAD_RESPONSE.format(detail=f"HTTP {resp.status_code}"),),
                attempts=attempts,
            )
        try:
            body = resp.json()
            warehouses = {str(k): int(v) for k, v in body["warehouses"].items()}
            as_of = datetime.fromisoformat(body["as_of"])
            if as_of.tzinfo is None:
                raise ValueError("as_of has no UTC offset")
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            return StockResult(
                part_number,
                STATUS_UNAVAILABLE,
                (FLAG_BAD_RESPONSE.format(detail=type(e).__name__),),
                attempts=attempts,
            )

        flags: list[str] = []
        out_of_stock = all(q <= 0 for q in warehouses.values())
        stale = self.now - as_of > self.max_age
        if out_of_stock:
            flags.append(FLAG_OUT_OF_STOCK)
        if stale:
            flags.append(FLAG_STALE.format(hours=self.max_age_hours, as_of=as_of.isoformat()))

        status = STATUS_OUT_OF_STOCK if out_of_stock else STATUS_STALE if stale else STATUS_OK
        return StockResult(part_number, status, tuple(flags), warehouses, as_of, attempts)

"""Settings from the environment (.env) and the approval rules file."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    """Environment value, or the default when the variable is unset or empty."""
    value = os.getenv(name, "").strip()
    return value or default


def _path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else PROJECT_ROOT / p


@dataclass(frozen=True)
class Settings:
    reporting_db_path: Path
    stock_api_url: str
    drafts_path: Path
    approval_rules_path: Path
    database_path: Path = Path("quote_approvals.db")
    stock_api_timeout_seconds: float = 2.0
    stock_api_retries: int = 3
    stock_api_backoff_base_seconds: float = 0.5


def load_settings() -> Settings:
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    return Settings(
        reporting_db_path=_path(_env("REPORTING_DB_PATH", "data/reporting_db")),
        stock_api_url=_env("STOCK_API_URL", "http://127.0.0.1:8080").rstrip("/"),
        drafts_path=_path(_env("DRAFTS_PATH", "data/draft_quotes.json")),
        approval_rules_path=_path(_env("APPROVAL_RULES_PATH", "config/approval_rules.json")),
        database_path=_path(_env("DATABASE_PATH", "quote_approvals.db")),
        stock_api_timeout_seconds=float(_env("STOCK_API_TIMEOUT_SECONDS", "2.0")),
        stock_api_retries=int(_env("STOCK_API_RETRIES", "3")),
        stock_api_backoff_base_seconds=float(_env("STOCK_API_BACKOFF_BASE_SECONDS", "0.5")),
    )


@dataclass(frozen=True)
class ApprovalRules:
    specialist_max_discount_pct: Decimal
    manager_max_discount_pct: Decimal
    manager_total_threshold: Decimal
    confidence_min: Decimal
    stock_max_age_hours: int
    export_max_age_hours: int
    duplicate_window_hours: int
    current_time: datetime


def load_approval_rules(path: Path) -> ApprovalRules:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    current_time = datetime.fromisoformat(raw["current_time"])
    if current_time.tzinfo is None:
        raise ValueError("current_time must include a UTC offset")
    return ApprovalRules(
        specialist_max_discount_pct=Decimal(str(raw["specialist_max_discount_pct"])),
        manager_max_discount_pct=Decimal(str(raw["manager_max_discount_pct"])),
        manager_total_threshold=Decimal(str(raw["manager_total_threshold"])),
        confidence_min=Decimal(str(raw["confidence_min"])),
        stock_max_age_hours=int(raw["stock_max_age_hours"]),
        export_max_age_hours=int(raw["export_max_age_hours"]),
        duplicate_window_hours=int(raw["duplicate_window_hours"]),
        current_time=current_time,
    )

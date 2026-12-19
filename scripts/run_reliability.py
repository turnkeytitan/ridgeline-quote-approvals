"""Reliability check: run the sample pipeline twice against the mock stock API.

Run 1  stock API down: mock on port 8081 with MOCK_FAILURE_RATE=1 (every call returns 503).
Run 2  old export: normal mock on port 8080, reporting DB read from a temporary copy whose
       export_metadata.json says exported_at is 3 days before the rules' current time.

Both runs must still process all drafts: every draft routed (or marked duplicate), none blocked.
Nothing is written to data/, outputs/ or the quotes database.

Usage:
    python scripts/run_reliability.py [--down-port 8081] [--normal-port 8080]
                                      [--backoff 0.05] [--latency-ms 150]
Exit code 0 when both runs pass the check, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import load_approval_rules, load_settings  # noqa: E402
from app.pipeline import STATUS_DUPLICATE, DraftResult, run_pipeline  # noqa: E402
from app.reference_data import load_reference_data  # noqa: E402
from app.routing import FLAG_EXPORT_STALE, STATUS_APPROVER_REQUIRED, STATUS_SPECIALIST_ONLY  # noqa: E402
from app.stock_client import FLAG_NOT_FOUND, FLAG_OUT_OF_STOCK, FLAG_STALE, FLAG_UNAVAILABLE, StockClient  # noqa: E402

MOCK_SCRIPT = PROJECT_ROOT / "data" / "mock_stock_api.py"
ROUTED = {STATUS_SPECIALIST_ONLY, STATUS_APPROVER_REQUIRED}

EXPORT_STALE_PREFIX = FLAG_EXPORT_STALE.split("{")[0]
STOCK_STALE_PREFIX = FLAG_STALE.split("{")[0]


# --- mock process ------------------------------------------------------------

def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


class MockStockAPI:
    """Starts data/mock_stock_api.py as a subprocess (the data folder is only read)."""

    def __init__(self, port: int, failure_rate: float | None = None, latency_ms: int | None = None):
        self.port = port
        self.env = dict(os.environ, PORT=str(port))
        if failure_rate is not None:
            self.env["MOCK_FAILURE_RATE"] = str(failure_rate)
        if latency_ms is not None:
            self.env["MOCK_LATENCY_MS"] = str(latency_ms)
        self.proc: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "MockStockAPI":
        if _port_open(self.port):
            raise RuntimeError(f"port {self.port} is already in use; stop that process or pick another port")
        self.proc = subprocess.Popen(
            [sys.executable, str(MOCK_SCRIPT)],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 10
        while not _port_open(self.port):
            if self.proc.poll() is not None or time.monotonic() > deadline:
                self.__exit__()
                raise RuntimeError(f"mock stock API did not start on port {self.port}")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


# --- summary -----------------------------------------------------------------

@dataclass
class RunSummary:
    name: str
    total: int = 0
    routed: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    stock_unavailable: list[str] = field(default_factory=list)
    stale_report: list[str] = field(default_factory=list)
    stale_stock: list[str] = field(default_factory=list)
    out_of_stock: list[str] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blocked and len(self.routed) + len(self.duplicates) == self.total

    def lines(self) -> list[str]:
        def ids(xs):
            return ", ".join(xs) if xs else "none"

        return [
            f"== {self.name}",
            f"  drafts: {self.total}  routed: {len(self.routed)}  duplicates: {len(self.duplicates)}"
            f"  blocked: {len(self.blocked)}",
            f"  stock unavailable after retries: {ids(self.stock_unavailable)}",
            f"  stale report (old export):       {ids(self.stale_report)}",
            f"  stale stock:                     {ids(self.stale_stock)}",
            f"  out of stock:                    {ids(self.out_of_stock)}",
            f"  not found:                       {ids(self.not_found)}",
            f"  check: {'PASS' if self.ok else 'FAIL'} (every draft routed or marked duplicate, none blocked)",
        ]


def summarize(name: str, results: list[DraftResult]) -> RunSummary:
    s = RunSummary(name, total=len(results))
    for r in results:
        if r.status == STATUS_DUPLICATE and r.duplicate_of:
            s.duplicates.append(r.draft_id)
        elif r.status in ROUTED and not (r.status == STATUS_APPROVER_REQUIRED and r.approver_id is None):
            s.routed.append(r.draft_id)
        else:
            s.blocked.append(r.draft_id)

        reasons = [f["reason"] for f in r.specialist_review_flags]
        checks = [
            (s.stock_unavailable, lambda x: x.startswith(FLAG_UNAVAILABLE)),
            (s.stale_report, lambda x: x.startswith(EXPORT_STALE_PREFIX)),
            (s.stale_stock, lambda x: x.startswith(STOCK_STALE_PREFIX)),
            (s.out_of_stock, lambda x: x == FLAG_OUT_OF_STOCK),
            (s.not_found, lambda x: x == FLAG_NOT_FOUND),
        ]
        for bucket, match in checks:
            if any(match(x) for x in reasons):
                bucket.append(r.draft_id)
    return s


# --- runs --------------------------------------------------------------------

def _load_drafts(settings) -> list[dict]:
    return json.loads(Path(settings.drafts_path).read_text(encoding="utf-8"))["drafts"]


def _run(name: str, settings, rules, ref, stock_url: str, backoff: float) -> RunSummary:
    with StockClient.from_settings(settings, rules, base_delay=backoff) as stock:
        stock.base_url = stock_url
        results = run_pipeline(_load_drafts(settings), ref, rules, stock)
    return summarize(name, results)


def run_stock_down(port: int = 8081, backoff: float = 0.05, latency_ms: int | None = None) -> RunSummary:
    settings = load_settings()
    rules = load_approval_rules(settings.approval_rules_path)
    ref = load_reference_data(settings.reporting_db_path)
    with MockStockAPI(port, failure_rate=1, latency_ms=latency_ms) as mock:
        return _run(f"Run 1: stock API always 503 ({mock.url})", settings, rules, ref, mock.url, backoff)


def make_old_export_copy(src: Path, dest: Path, exported_at: str) -> Path:
    """Copy the reporting DB folder to dest and rewrite exported_at there (src is not modified)."""
    shutil.copytree(src, dest)
    meta_path = dest / "export_metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["exported_at"] = exported_at
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return dest


def run_old_export(port: int = 8080, backoff: float = 0.05, latency_ms: int | None = None,
                   days_old: int = 3) -> RunSummary:
    settings = load_settings()
    rules = load_approval_rules(settings.approval_rules_path)
    exported_at = (rules.current_time - timedelta(days=days_old)).isoformat()
    with tempfile.TemporaryDirectory(prefix="reporting_db_copy_") as tmp:
        copy = make_old_export_copy(settings.reporting_db_path, Path(tmp) / "reporting_db", exported_at)
        ref = load_reference_data(copy)
        with MockStockAPI(port, latency_ms=latency_ms) as mock:
            name = f"Run 2: normal mock ({mock.url}), export {days_old} days old (exported_at {exported_at})"
            return _run(name, settings, rules, ref, mock.url, backoff)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--down-port", type=int, default=8081)
    p.add_argument("--normal-port", type=int, default=8080)
    p.add_argument("--backoff", type=float, default=0.05, help="retry backoff base in seconds")
    p.add_argument("--latency-ms", type=int, default=None, help="mock latency (default: mock's own)")
    args = p.parse_args(argv)

    summaries = [
        run_stock_down(args.down_port, args.backoff, args.latency_ms),
        run_old_export(args.normal_port, args.backoff, args.latency_ms),
    ]
    for s in summaries:
        print("\n".join(s.lines()))
    ok = all(s.ok for s in summaries)
    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Stock client tests against real local HTTP servers (fakes of the stock API)."""

import json
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.config import PROJECT_ROOT, Settings, load_approval_rules
from app.stock_client import (
    FLAG_NOT_FOUND,
    FLAG_OUT_OF_STOCK,
    FLAG_UNAVAILABLE,
    STATUS_NOT_FOUND,
    STATUS_OK,
    STATUS_OUT_OF_STOCK,
    STATUS_STALE,
    STATUS_UNAVAILABLE,
    StockClient,
)

CENTRAL = timezone(timedelta(hours=-5))
NOW = datetime(2026, 10, 12, 9, 30, tzinfo=CENTRAL)
FRESH = "2026-10-12T08:00:00-05:00"


def stock_body(part, warehouses, as_of=FRESH):
    return {"part_number": part, "warehouses": warehouses, "as_of": as_of}


class FakeStockAPI:
    """Serves scripted responses. `script` is a list of (status, body) or "hang";
    the last entry repeats once the list is used up."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.paths = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.paths.append(self.path)
                step = fake.script[min(fake.calls, len(fake.script) - 1)]
                fake.calls += 1
                if step == "hang":
                    time.sleep(0.5)
                    return
                status, body = step
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    servers = []

    def make(script):
        s = FakeStockAPI(script)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


def client(url, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("max_age_hours", 24)
    kw.setdefault("timeout", 0.2)
    kw.setdefault("retries", 3)
    kw.setdefault("base_delay", 0)  # tests run without waiting
    return StockClient(url, **kw)


UNAVAILABLE_503 = (503, {"error": "service_unavailable", "retry_after_seconds": 2})


def test_always_503_returns_unavailable_without_raising(fake):
    api = fake([UNAVAILABLE_503])
    with client(api.url, retries=3) as c:
        r = c.get_stock("RL171482")
    assert r.status == STATUS_UNAVAILABLE
    assert r.flags == (FLAG_UNAVAILABLE,)
    assert r.attempts == 4 and api.calls == 4   # first try + 3 retries


def test_fails_twice_then_works(fake):
    ok = (200, stock_body("RL171482", {"DAL": 101, "PHX": 91, "ATL": 66}))
    api = fake([UNAVAILABLE_503, UNAVAILABLE_503, ok])
    with client(api.url, retries=3) as c:
        r = c.get_stock("RL171482")
    assert r.status == STATUS_OK
    assert r.flags == ()
    assert r.attempts == 3 and api.calls == 3
    assert r.warehouses == {"DAL": 101, "PHX": 91, "ATL": 66}
    assert r.total_qty == 258
    assert r.as_of == datetime(2026, 10, 12, 8, 0, tzinfo=CENTRAL)
    assert api.paths == ["/v1/stock/RL171482"] * 3


def test_backoff_is_exponential(fake):
    api = fake([UNAVAILABLE_503])
    delays = []
    with client(api.url, retries=3, base_delay=0.5, sleep=delays.append) as c:
        c.get_stock("RL1")
    assert delays == [0.5, 1.0, 2.0]


def test_timeout_is_retried_then_unavailable(fake):
    api = fake(["hang"])
    with client(api.url, retries=1, timeout=0.1) as c:
        r = c.get_stock("RL1")
    assert r.status == STATUS_UNAVAILABLE and r.flags == (FLAG_UNAVAILABLE,)
    assert r.attempts == 2


def test_timeout_then_success(fake):
    api = fake(["hang", (200, stock_body("RL1", {"DAL": 5}))])
    with client(api.url, retries=2, timeout=0.1) as c:
        r = c.get_stock("RL1")
    assert r.status == STATUS_OK and r.attempts == 2


def test_connection_error_is_retried_then_unavailable():
    with socket.socket() as s:   # grab a free port, then close it so nothing listens
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with client(f"http://127.0.0.1:{port}", retries=2) as c:
        r = c.get_stock("RL1")
    assert r.status == STATUS_UNAVAILABLE and r.flags == (FLAG_UNAVAILABLE,)
    assert r.attempts == 3


def test_404_is_not_found_and_not_retried(fake):
    api = fake([(404, {"error": "not_found", "part_number": "RL000000"})])
    with client(api.url) as c:
        r = c.get_stock("RL000000")
    assert r.status == STATUS_NOT_FOUND
    assert r.flags == (FLAG_NOT_FOUND,)
    assert api.calls == 1


def test_zero_in_every_warehouse_is_out_of_stock(fake):
    api = fake([(200, stock_body("RL110322", {"DAL": 0, "PHX": 0, "ATL": 0}))])
    with client(api.url) as c:
        r = c.get_stock("RL110322")
    assert r.status == STATUS_OUT_OF_STOCK
    assert r.flags == (FLAG_OUT_OF_STOCK,)


def test_zero_in_some_warehouses_is_ok(fake):
    api = fake([(200, stock_body("RL104165", {"DAL": 25, "PHX": 28, "ATL": 0}))])
    with client(api.url) as c:
        assert c.get_stock("RL104165").status == STATUS_OK


@pytest.mark.parametrize(
    "as_of, expected",
    [
        ("2026-10-11T09:30:00-05:00", STATUS_OK),     # exactly 24h old: not older than max
        ("2026-10-11T09:29:59-05:00", STATUS_STALE),  # just over 24h
        ("2026-10-10T08:00:00-05:00", STATUS_STALE),  # RL107944 in the fixture
        ("2026-10-12T14:00:00Z", STATUS_OK),          # other offset, compared as instants
    ],
)
def test_stale_reading(fake, as_of, expected):
    api = fake([(200, stock_body("RL107944", {"DAL": 92}, as_of))])
    with client(api.url) as c:
        r = c.get_stock("RL107944")
    assert r.status == expected
    if expected == STATUS_STALE:
        assert len(r.flags) == 1 and r.flags[0].startswith("stock reading older than 24h")


def test_out_of_stock_and_stale_reports_both_flags(fake):
    api = fake([(200, stock_body("RLX", {"DAL": 0}, "2026-10-01T00:00:00-05:00"))])
    with client(api.url) as c:
        r = c.get_stock("RLX")
    assert r.status == STATUS_OUT_OF_STOCK
    assert r.flags[0] == FLAG_OUT_OF_STOCK and r.flags[1].startswith("stock reading older")


def test_malformed_body_is_unavailable(fake):
    api = fake([(200, {"unexpected": True})])
    with client(api.url) as c:
        r = c.get_stock("RL1")
    assert r.status == STATUS_UNAVAILABLE and "unexpected response" in r.flags[0]


def test_from_settings_uses_config_and_rules(fake):
    api = fake([UNAVAILABLE_503])
    rules = load_approval_rules(PROJECT_ROOT / "config" / "approval_rules.json")
    settings = Settings(
        reporting_db_path=PROJECT_ROOT, stock_api_url=api.url, drafts_path=PROJECT_ROOT,
        approval_rules_path=PROJECT_ROOT, stock_api_timeout_seconds=0.2,
        stock_api_retries=2, stock_api_backoff_base_seconds=0,
    )
    with StockClient.from_settings(settings, rules) as c:
        assert c.now == rules.current_time and c.max_age_hours == 24
        r = c.get_stock("RL1")
    assert r.status == STATUS_UNAVAILABLE and r.attempts == 3

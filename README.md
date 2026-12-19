# Ridgeline Quote Approvals

## Repository

https://github.com/turnkeytitan/ridgeline-quote-approvals

| Path | What it is |
|---|---|
| `app/` | The service: `config.py`, `reference_data.py`, `pricing.py`, `stock_client.py`, `routing.py`, `duplicates.py`, `pipeline.py`, `db.py`, `api.py` |
| `config/approval_rules.json` | The approval policy as data (limits, thresholds, current time) |
| `data/` | The data pack, unchanged (read only) |
| `outputs/routing_results.json` | Routing result for the 10 sample drafts |
| `scripts/run_reliability.py` | Runs the pipeline with the stock API down and with an old export |
| `tests/` | pytest suite (103 tests) |
| `.env.example` | Environment variable names (no values) |
| `.chat-history/` | The AI assistant's log of the session |

## How to Run

Python 3.11+ (developed on 3.13). Commands are for PowerShell on Windows; on macOS/Linux use `source .venv/bin/activate` and `cp`.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # optional: empty values use the defaults
```

**Start the mock stock API** (its own terminal, port 8080):

```powershell
python data/mock_stock_api.py
```

**Process the sample drafts.** This writes `outputs/routing_results.json` and stores the quotes in `quote_approvals.db`:

```powershell
python -m app.pipeline
```

**Start the review API** on http://127.0.0.1:8000 (interactive docs at `/docs`):

```powershell
uvicorn app.api:app --reload
```

Every request needs an `X-User-ID` header with an id from `data/reporting_db/approvers.csv`:

```powershell
curl.exe -H "X-User-ID: S01" "http://127.0.0.1:8000/quotes?status=pending_specialist"
curl.exe -X POST -H "X-User-ID: S01" http://127.0.0.1:8000/quotes/DQ-24102/approve
curl.exe -X POST -H "X-User-ID: U01" http://127.0.0.1:8000/quotes/DQ-24102/approve
```

**Run the tests.** One command from the project root. No server is needed: the tests start their own fake stock servers.

```powershell
python -m pytest
```

**Reliability check** (starts and stops the mock itself on ports 8081 and 8080):

```powershell
python scripts/run_reliability.py
```

## Approach

**Pipeline** (`app/pipeline.py`). The drafts are processed in file order:
1. Find duplicates.
2. Price the quote.
3. Check stock once per distinct part.
4. Route the quote.
5. Write the JSON output and store the quotes, approval requests and audit rows in SQLite.

**Pricing** (`app/pricing.py`). Everything uses `Decimal` and is rounded half up to 2 decimals.
- **Line price:** the customer's contract price if it is valid on the rules' current date (start and end dates included). Otherwise the list price.
- **Expired contract:** the line uses the list price and is flagged.
- **Unknown part:** the line is priced at 0 and flagged.
- **Discount:** the proposed discount is applied to each line.
- **Effective discount:** `1 − net total / total at list price`.

Because contract prices are already below list, the effective discount can be higher than the proposed one. For example, DQ-24107 proposes 12% but comes out at 15.38%, so it needs a manager.

**Stock** (`app/stock_client.py`). The client calls `GET /v1/stock/{part}` and returns a status and readable flags for each part:
- `ok`
- `not_found` (404)
- `out_of_stock` (0 in every warehouse)
- `stale` (`as_of` older than 24h)
- `unavailable`

**Routing** (`app/routing.py`). A quote specialist signs off every quote first. Then:

| Effective discount / net total | Next approver |
|---|---|
| ≤ 15% and net < $25,000 | none: specialist only |
| > 15% up to 25%, or net ≥ $25,000 | regional manager for the customer's region |
| > 25% | VP of Sales |

- If the approver is out of office on the rules' current date, the quote goes to their `backup_approver_id`. If the backup is also out, it moves on to the next backup.
- Lines are flagged for the specialist when:
  - extraction confidence is below 0.85
  - stock is out, stale or not found
  - pricing raised a flag
- The whole quote is flagged when the reporting export is older than 36h.

**Where the rules live.** Every limit is in `config/approval_rules.json`:
- discount limits: 15 and 25
- net threshold: 25,000
- minimum confidence: 0.85
- stock age: 24h
- export age: 36h
- duplicate window: 24h
- current time: 2026-10-12 09:30 Central

The code reads them through `load_approval_rules`, and none are written into the code. Tests change them to prove it.

**Review flow** (`app/api.py`, `app/db.py`):
- A quote starts as `pending_specialist`.
- A specialist approves it. It becomes `approved` if the routing was specialist only, otherwise `pending_approver`.
- Then only the routed approver can approve.
- Reject works at either stage.
- Every action updates the quote, fills in its approval row and writes an audit row (who, what, when, status before and after).

**What is stubbed:**
- `POST /quotes/{id}/edit` returns 501. A real edit would re-price the quote, re-check stock, re-route it and reset its approvals.
- Identity is a plain `X-User-ID` header, not real sign-in.
- "Now" for the policy is the fixed time in the config.
- Nothing is sent to SAP or to customers, and nobody is notified.
- The reporting export is read straight from the CSVs.

**No quote reaches a customer without a person approving it.** The service never sends anything. A quote can only become `approved` through the review API, and every path there starts with a specialist's sign-off.

**The decision that matters most.** Data problems never block a quote and never decide anything on their own; they become flags for the specialist, who signs off every quote anyway. A stock outage, a stale reading, an old export, low confidence or an expired contract still produces a priced, routed quote. A person decides what to do about it: backorder, substitute, re-check or reject. This matches the policy rule that a person signs off every quote and approves any price change. It also keeps the queue moving when Ridgeline IT's stock API is unreliable.

## Reliability

- **Stock API retries.** Each call has a timeout (2s). A 503, a timeout or a connection error is retried with exponential backoff (0.5s, 1s, 2s; 3 retries by default; all set in `.env`). When retries run out, the client returns `unavailable` instead of raising. The quote is still priced and routed, with a whole-quote flag "stock unavailable after retries: …". A 404 is not retried. Each distinct part is looked up once per run.
- **Stale or unavailable data:**
  - A stock reading older than 24h is flagged on its line.
  - A reporting export older than 36h is flagged on the whole quote.
  - Both flag for the specialist to confirm, and neither blocks.
  - **A day-old export** (about 24h) is within the policy's 36h limit, so it is used without a flag. The sample export is 31.5h old at the policy time. The nightly export normally runs at 02:00, so a missed night pushes it past 36h and every quote gets the old-export flag.
  - **Pricing data issues:** an expired contract or a part missing from products are flagged on their line.
  - `scripts/run_reliability.py` proves this. In Run 1 every stock call returns 503, and all 9 quotes are still routed with the unavailable flag. In Run 2 the export is 3 days old (read from a temporary copy), and all 9 are routed with the old-export flag plus the usual stock flags. In both runs DQ-24110 is the duplicate and no draft is blocked.
- **Duplicates.** A draft with the same `rfq_id` and the same lines (part and quantity, in any order) as an earlier draft created within 24h gets status `duplicate` and `duplicate_of`. It is not priced, has no approval request, and the API refuses to approve or reject it (409). In the sample, DQ-24110 is a duplicate of DQ-24102.
- **Roles.**
  - **Who the user is:** taken from `X-User-ID` and looked up in `approvers.csv`. A missing header gives 401 and an unknown user gives 403.
  - **Specialist stage:** only `quote_specialist` users can act.
  - **Approver stage:** only the routed `approver_id` can act. A manager who is out of office (U02) gets 403, and their backup (U04) can approve.
  - **Refused actions:** they change nothing.
  - **Production:** SSO (OIDC) tokens instead of a header, with roles, regions and out-of-office status from the identity provider or HR system. The approver check stays on the server, per quote and per stage.
- **Double approvals and lost quotes.** Mostly built here; the rest is explained:
  - **Double approvals:** each status change is a conditional update (`WHERE status = <expected>`) inside one transaction with its approval row and audit row. Two reviewers clicking at once can't both succeed: the second gets 409. Approving an already approved or rejected quote also gets 409.
  - **Lost quotes:** saving the pipeline results is one transaction, and saving again skips drafts already stored. Re-running after a crash neither loses nor duplicates quotes.
  - **Production:** drafts come from a durable queue with at-least-once delivery. Each draft is acknowledged only after its quote is committed, with a unique key on draft_id (and on RFQ plus lines for duplicates). A nightly reconciliation checks that every draft the extraction team sent has a quote.
- **Read-only sources.** The service never writes to SAP or to the reporting database. Its own data lives in a separate SQLite file. The tests fail if anything in `data/` or `outputs/` changes during a run.

## Production

```mermaid
flowchart LR
    EXT[Extraction team<br/>draft quotes] -->|queue| ING[Ingest worker<br/>duplicates, pricing, stock, routing]
    RDB[(Reporting DB replica<br/>read only, nightly)] -->|read| ING
    STK[Stock API<br/>Ridgeline IT, hourly] -->|read, retries + cache| ING
    RULES[(Approval rules<br/>versioned, admin-edited)] --> ING
    ING --> PG[(Postgres<br/>quotes, approvals, audit log)]
    PG <--> API[Review API]
    UI[Reviewer UI / Teams] -->|SSO token| API
    IDP[Identity provider<br/>roles, regions, out of office] --> API
    API -->|approved quote PDF / email| CUST[Customer]
    SAP[(SAP<br/>system of record)] -.->|nightly export only| RDB
    ING & API --> OBS[Metrics, logs, alerts]
```

Nothing in the diagram writes to SAP. SAP only feeds the reporting database through its existing nightly export.

**1. Deployment and connecting to Ridgeline's systems without writing to SAP**
- Run two containers on Ridgeline's cloud or on-premises container platform, behind the company network and SSO: the review API and an ingest worker. Both are built and released through one CI/CD pipeline (tests, then staging, then production).
- Postgres (managed) replaces SQLite for quotes, approvals and the audit log. Secrets come from a vault, never from `.env` files.
- **Inputs:**
  - drafts arrive from the extraction team through a queue
  - prices come from a read-only replica of the reporting database
  - stock comes from the hourly stock API, read only
- **SAP:** the service never writes to it. The approved quote goes to the customer as the document the specialist approved. Entering the order in SAP stays the current manual or IT-owned process until a write integration is approved.

**2. What to monitor**
- **Time from draft to approval,** the main business metric. Measure from the draft's `created_at` to the final approval in the audit log. Track the median and 90th percentile, and split it by stage: waiting for a specialist versus waiting for an approver, by approver and by region. This shows whether the 4–6 hour manager wait is shrinking.
- **Queues:** quotes waiting at each stage and the oldest waiting quote. Alert when a quote waits too long for one approver, which suggests rerouting to the backup.
- **Data health:**
  - stock API errors, latency and retries
  - share of quotes flagged stock unavailable or stale
  - age of the reporting export (alert above 36h)
- **Workflow mix:** how many quotes are specialist only, manager or VP; how many are duplicates, rejected, or have low-confidence lines. That last one is feedback for the extraction team.
- **Service health:** error rates, a health endpoint, and alerts on failed transactions or worker backlog.

**3. Changing approval rules without a code release**
- The rules are already data (`config/approval_rules.json`), and the code reads every limit from there. In production they move into a rules table in Postgres, edited through a small admin screen by Sales Operations.
- Each change is validated: limits must make sense, for example the specialist limit can't exceed the manager limit. Changes are versioned, take effect from a chosen date, and are audited (who changed what and when). Each quote records the rules version it was routed with.
- The service reloads rules without a restart. A preview runs the new rules against recent quotes before they go live.
- Approvers, regions, backups and out-of-office already come from data (the reporting database now, the identity provider or HR system later), so org changes need no release either.

**4. With two more weeks**
- **Build editing:** change lines or the discount, then re-price, re-check stock, re-route, reset approvals and audit every field's before and after values.
- **A simple reviewer UI or Teams cards** showing the flags, with one-click approve or reject, and notifications when a quote reaches someone's queue.
- **Postgres and queue-based ingest,** with SSO in place of the `X-User-ID` header.
- **The draft-to-approval dashboard and alerts** described above, and automatic reassignment when an approver is out or waits too long.
- **Use the bulk stock endpoint** with a short cache and a circuit breaker. Re-check stock right before a quote is sent.
- **A rules admin screen** with versioning and a preview.
- **Load testing** at 400+ RFQs a week, and a review of the edge cases with Ridgeline's quote specialists.

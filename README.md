# Watchtower

Real-time deterministic transaction risk and fraud rule engine exposing `GET /health` and `POST /decide` over HTTP.

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI 0.166](https://img.shields.io/badge/FastAPI-0.166.0-009688?logo=fastapi&logoColor=white)
![Tests 9%2F9](https://img.shields.io/badge/Engine%20Tests-9%2F9%20Passing-2EA44F)

---

## 1. Overview

Watchtower evaluates streams of banking events—logins, SIM swaps, device changes, beneficiary additions, salary/remittance credits, transfers, card payments, MFS cash-outs, bill payments, analyst verdicts, and mid-night rule updates—and returns a single deterministic JSON decision for every event synchronously over HTTP.

The service is designed around four core operational challenges:

1. **Dynamic natural-language rules:** Fraud rules arrive as English sentences inside `SESSION_START` and `RULES_UPDATE` payloads and take effect immediately for all subsequent events in that night while still reading full earlier session history.
2. **Strict monetary integrity:** Account balances, hold reservations, hourly analyst hold capacity, freezes, and `INTERNAL` transfer credits are maintained with arbitrary-precision integer arithmetic under per-session serialization.
3. **Unreliable network delivery:** Events within a night may arrive out of order, concurrently in bursts, duplicated, or dropped permanently. Watchtower reorders each session strictly by `seq`, bounds waiting with `gap_timeout_ms`, enforces idempotency, and rejects stale or mutated replays.
4. **Exact feature and rule semantics:** All 8 built-in facts and 40+ windowed features are driven from a single machine-readable registry (`shared/keywords.json`) with strict JSON typing (`bool` is never treated as `int`) and spec-exact missing-value handling.

---

## 2. Live Service

| Item | Value |
|---|---|
| Base URL | `<DEPLOYED_BASE_URL>` *(update after Render deployment)* |
| Health endpoint | `GET /health` → `200 {"status": "ok"}` |
| Decision endpoint | `POST /decide` → `200` decision body, or `400` / `409` `{"error": "<CODE>"}` |

### Example Requests

```bash
# Health check
curl -s http://localhost:8000/health
# {"status":"ok"}

# Submit an event to POST /decide
curl -s -X POST http://localhost:8000/decide \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "S-014",
    "seq": 1,
    "type": "SESSION_START",
    "ts": "2026-12-10T22:30:00+06:00",
    "received_at": "2026-12-10T22:30:00+06:00",
    "config": {
      "night_start": "2026-12-10T22:30:00+06:00",
      "night_end": "2026-12-11T04:00:00+06:00",
      "hold_capacity_per_hour": 5,
      "gap_timeout_ms": 1500,
      "accounts": [{"account_id": "A-113", "customer_id": "C-113", "balance": 80000}],
      "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
    }
  }'
# {"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}
```

---

## 3. Architecture

### 3.1 System Request Flow

```mermaid
flowchart LR
    C[Client / Grader] -->|HTTPS POST /decide| H[app/main.py<br/>Raw Bytes + JSON Parse]
    H --> V[app/validation.py<br/>Stateless 400 Checks]
    V --> S[app/session.py<br/>Per-Session Lock, Seq Buffer,<br/>Gap Timer, Idempotency Store]
    S -->|SESSION_START / RULES_UPDATE| RL[app/rules_loader.py<br/>COMPILER=stub or real]
    S -->|In-Order Event| P[app/pipeline.py<br/>Steps 1-7 Orchestration]
    P --> F[app/features.py + app/facts.py<br/>shared/keywords.json]
    P --> E[app/engine.py + app/policy.py<br/>Deterministic Rule Evaluation]
    P --> L[app/ledger.py + app/history.py<br/>Balances, Holds, Freezes, History]
    RL --> E
    P --> R[JSON Response]
```

- **`app/main.py`** handles HTTP transport only: `GET /health` and `POST /decide`. It reads raw request bytes regardless of `Content-Type`, rejects non-standard JSON constants (`NaN`/`Infinity`), and overrides framework handlers so every error is returned as `{"error": "<CODE>"}`.
- **`app/validation.py`** performs stateless schema, enum, timestamp (`+06:00`), strict-type, and account validation before session state is touched so `400` responses never consume a `seq` slot.
- **`app/session.py`** isolates each `session_id` behind its own `asyncio.Lock`, runs a single in-order processor loop per session, buffers out-of-order arrivals, manages gap timers, and enforces duplicate and stale-sequence semantics.
- **`app/pipeline.py`** executes the 7-step banking pipeline atomically after computing all facts and rule outcomes so an error can never corrupt balances.
- **`app/ledger.py` & `app/history.py`** store integer-only balances, open hold reservations, Dhaka-hour hold counters, permanent freezes, confirmed-fraud payees, and key-indexed session history.
- **`app/features.py`, `app/facts.py`, `app/engine.py`, `app/policy.py`** compute built-ins and windowed features from `shared/keywords.json`, evaluate compiled rules in `(priority, id)` order, and apply named ambiguity switches.

### 3.2 Per-Session Ordering & Idempotency State Flow

```mermaid
stateDiagram-v2
    [*] --> Incoming: Validated event (seq)
    Incoming --> StoredHit: seq in stored
    StoredHit --> ReturnFirst: canonical payload matches
    StoredHit --> PayloadMismatch409: canonical payload differs

    Incoming --> InFlightHit: seq is currently compiling/running
    InFlightHit --> ShareFuture: canonical payload matches
    InFlightHit --> PayloadMismatch409: canonical payload differs

    Incoming --> Stale409: seq in given_up OR seq < next_seq OR session ended
    Incoming --> ProcessNow: seq == next_seq
    Incoming --> Parked: seq > next_seq

    Parked --> ShareFuture: duplicate arrives with same payload
    Parked --> PayloadMismatch409: duplicate arrives with different payload
    Parked --> ProcessNow: predecessors arrive
    Parked --> GapExpired: gap_timeout_ms elapsed (missing seq not arrived)
    GapExpired --> ProcessNow: missing seqs marked given_up; advance next_seq

    ProcessNow --> Stored: commit ledger + history + full response
    Stored --> [*]
    ReturnFirst --> [*]
    ShareFuture --> [*]
    PayloadMismatch409 --> [*]
    Stale409 --> [*]
```

Every arriving `seq` is classified under the session lock without holding the lock across rule compilation. A `seq` that has already arrived and is compiling is never considered missing by the gap timer.

### 3.3 Rule Compilation Flow

```mermaid
flowchart LR
    RS[Ruleset JSON<br/>English rule texts] --> RL[app/rules_loader.py<br/>env COMPILER=stub or real]
    RL -->|stub default| STUB[app/compiler_stub.py<br/>Exact-text Night 0 rules]
    RL -->|real| L0[Layer 0: Text Hash Cache<br/>+ precompiled.json]
    L0 -->|cache miss| L1[Layer 1: Deterministic Outcome Regex<br/>decision, reason, freeze, stop]
    L0 -->|cache miss| L2[Layer 2: External Model Condition Compile<br/>Groq + Gemini failover, budget 5s]
    L1 --> L3[Layer 3: Schema, Type, Keyword,<br/>Number & Quoted-String Validator]
    L2 --> L3
    L3 --> OUT[Compiled Ruleset<br/>Engine always returns 200 ACK]
    STUB --> OUT
```

The engine communicates with the compiler strictly through the frozen contract `async def compile_ruleset(ruleset: dict, budget_s: float = 6.0) -> dict`. Currently `COMPILER=stub` (`app/compiler_stub.py`) is active on this branch; setting `COMPILER=real` switches to the `compiler/` package with zero engine code changes once merged.

---

## 4. Technology Stack

| Layer | Technology | Where Used | Why Chosen |
|---|---|---|---|
| Language | Python `3.12` (`.python-version`: `3.12.13`) | Entire codebase | Arbitrary-precision integers (`int`), mature `asyncio`, clean typing, Render native support |
| Web Framework | FastAPI `0.166.0` | `app/main.py` | Minimal async HTTP layer with full control over raw bytes and custom JSON error handlers |
| ASGI Server | Uvicorn (`standard`) `0.56.0` | Local & Render runtime | Fast single-process async event loop (`--workers 1`) for in-memory session state |
| HTTP Client | HTTPX `0.29.0` | `tests/engine/`, `compiler/` | Native async `ASGITransport` testing and non-blocking provider requests |
| Testing | Pytest `9.2.0` + `pytest-asyncio` `1.5.0` | `tests/engine/` | Fast async concurrency, gap-timer, and Night 0 replay verification |
| State Store | In-memory Python dataclasses & dicts | `app/session.py`, `app/ledger.py`, `app/history.py` | Isolated short-lived nights; zero external DB latency; matches ephemeral free-tier hosting |
| Rule Compilation | `app/rules_loader.py` (`stub` / `compiler/` via Groq & Gemini) | `SESSION_START`, `RULES_UPDATE` only | Strict separation: only English rule texts ever reach a compiler; event data stays 100% local |
| Hosting | Render (Native Python, Free Web Service) | Production deployment | Zero-Docker GitHub deploy with `.python-version` support and HTTPS |
| Source Control | Git + GitHub | Team branch workflow | Isolated workstream branches (`ws1-engine`, `ws2-compiler`, `ws3-qa`, `dev`, `main`) |

---

## 5. How the Hard Parts Work

- **Out-of-order delivery & gap timeout:** When `seq > next_seq`, the event is parked in `Session.parked` on an `asyncio.Future`. If no processor is running, a timer fires after `config.gap_timeout_ms` (1500 ms), marks unarrived predecessor `seq` numbers in `given_up`, advances `next_seq` to the lowest parked `seq`, and drains contiguous events in strict order. Arrived in-flight events (such as a compiling `RULES_UPDATE`) cancel the timer and are never timed out as missing.
- **Duplicates & stale events:** Every processed `seq` stores its canonical payload (with `received_at` excluded per policy `A4`) alongside its full first HTTP response. Replaying the exact same payload returns the exact stored response—even after rule updates or freezes. Replaying a different payload for a stored, in-flight, or parked `seq` returns `409 PAYLOAD_MISMATCH`. Late arrivals for given-up, skipped, or post-`SESSION_END` sequences return `409 STALE_SEQ`.
- **Money safety under concurrency:** All balance reads, rule evaluations, holds, debits, and credits for a session execute synchronously inside that session's `asyncio.Lock` with zero `await` points between reading and mutating a balance. All arithmetic uses Python `int`. Separate sessions have independent locks and never block each other.
- **Hold capacity & freeze:** Hold capacity is tracked per `(dhaka_date, dhaka_hour)` bucket from `event.ts` (`+06:00`). Only final `HOLD` decisions consume a slot, and capacity is never restored by verdicts. When capacity is exhausted, a `HOLD` becomes `APPROVE` with `reason_codes: ["HOLD_CAPACITY_EXCEEDED"]`, keeps `matched_rules` and `facts`, and debits normally. `FREEZE` triggers only when the final decision is `DECLINE` and a matched `DECLINE` rule specifies `freeze: true`; subsequent money-out events from that account decline at step 2, while money-in (`SALARY_CREDIT`, `REMITTANCE_IN`, and approved/captured `INTERNAL` credits) always credits.
- **Feature engine:** Loaded directly from `shared/keywords.json` into `app/features.py` with one generic evaluator per aggregation (`count`, `sum`, `max`, `distinct`, `latest_value`, `minutes_since`). History is indexed by `account_id`, `customer.id`, `card_id`, `device_id`, and `counterparty.account_id`. Windows use inclusive integer seconds `[t - W*60, t]`. Missing key on the current event returns `null` (never `0`). `distinct` compares `(type, value)` pairs so `1`, `"1"`, and `true` are distinct. `latest_value` inspects only the single latest matching event.
- **Rule engine:** Enabled rules are sorted by `(priority, id)` codepoint order. Reportable non-`event.*` facts are statically collected across **all** enabled rules (even rules after a `stop` rule or short-circuited branches). Every operator except `is_missing` evaluates to `False` on missing/null values or type mismatches (including `neq` and `not_in`). `contains_any` applies Unicode NFC normalization and lower-casing on both sides.
- **Strict data boundary:** The engine never makes outbound network calls and never passes customer profiles, account balances, memos, or transactions to any external provider. Free-text memos are treated strictly as opaque data.

---

## 6. Error Handling & Validation

Invalid (`400`) requests are rejected before touching session state and never consume their `seq`.

| HTTP Status | Error Code | Trigger Condition |
|---|---|---|
| `400` | `MALFORMED_JSON` | Empty body, invalid UTF-8/JSON, non-standard constants (`NaN`/`Infinity`), or non-object top-level JSON |
| `400` | `MISSING_FIELD` | Required envelope, event-type, or nested block field is absent or `null` (exception: `counterparty.first_seen` key is required, `null` is allowed; `memo` is optional) |
| `400` | `INVALID_FIELD` | Wrong strict JSON type (e.g., `bool` for `int`, float for `amount`), non-positive `amount`/`seq`/`ref_seq`, invalid enum (`rail`, `entry_mode`, `verdict`, `segment`, `age_band`), or malformed `+06:00` timestamp / date |
| `400` | `UNKNOWN_TYPE` | `type` is not one of the 15 specification event types |
| `400` | `UNKNOWN_SESSION` | Non-`SESSION_START` event arrives for a `session_id` that has not started |
| `400` | `UNKNOWN_ACCOUNT` | Money event `account_id` or `INTERNAL` transfer `counterparty.account_id` is not in `config.accounts` |
| `409` | `PAYLOAD_MISMATCH` | Duplicate `seq` arrives with a different canonical payload |
| `409` | `STALE_SEQ` | Event arrives for a `seq` that was already given up, skipped, or after `SESSION_END` |

`HTTP 422` is intentionally never emitted by the engine: `SESSION_START` and `RULES_UPDATE` always return the standard `200 ACK` (uncompilable rules are omitted and logged with warnings).

---

## 7. Design Decisions & Ambiguity Policy

All specification ambiguities are centralized as named switches in `app/policy.py`:

| ID | Ambiguity | Switch (`app/policy.py`) | Default Choice | Rationale |
|---|---|---|---|---|
| A1 | Multiple matching non-stop rules with different decisions | `COMBINE_DECISION` | `"most_severe"` (`DECLINE > HOLD > APPROVE`) | Prevents a permissive rule from overriding a fraud block |
| A2 / A10 | `reason_codes` across multiple matched rules (including `NONE`) | `REASON_MODE` | `"all_matched_dedup_drop_none"` | Preserves evaluation order, removes duplicates, drops `NONE` unless all are `NONE` |
| A3 | Gap timer start point | `GAP_TIMER_START` | `"first_parked"` | Starts when the first event parks behind a missing `seq`; subsequent gaps get fresh timers |
| A4 | Duplicate comparison fields | `DUP_IGNORE_FIELDS` | `{"received_at"}` | Network redeliveries can carry later `received_at` timestamps |
| A5 | Event arriving after `SESSION_END` | `AFTER_END` | `"stale"` | Returns `409 STALE_SEQ` and resolves any residual parked events |
| A6 | Integral float amount (`5.0`) | `FLOAT_AMOUNT_INVALID` | `True` | Enforces strict integer JSON type (`400 INVALID_FIELD`) |
| A7 | `FRAUD` verdict referencing unseen/future `seq` | `VERDICT_UNKNOWN_MARKS` | `False` | Payee identity is unknown for unprocessed sequences |
| A8 | Unknown `customer.segment` or `age_band` | `STRICT_CUSTOMER_ENUMS` | `True` | Rejects unlisted enum values with `400 INVALID_FIELD` |
| A9 | Unlisted fields on events (e.g., `device_id` on `MFS_CASHOUT`) | `READ_UNLISTED_FIELDS` | `False` | Follows §7.2 ("Fields not listed in this document may appear; ignore them") |

---

## 8. Testing

### Engine Tests (Implemented & Verified)

| Suite | File | Coverage | Latest Result |
|---|---|---|---|
| Night 0 Replay | `tests/engine/test_night0.py` | Replays `tests/nights/Night_0.json` end-to-end including concurrent out-of-order wave `[4, 3]`, asserting status, decision, reasons, matched rules, actions, `balance_after`, and all `facts` | **Passed** |
| Comprehensive Traps | `tests/engine/test_engine_comprehensive.py` | Traps T1–T41: raw bytes, validation codes, `SESSION_START` duplicate/mismatch, in-flight compile vs gap timer, gap timeout + `STALE_SEQ`, hourly hold capacity, freeze, `INTERNAL` credits to frozen receiver, verdicts, 30-request concurrent rush, cross-session isolation, 64-bit ints, Bangla NFC `contains_any` | **Passed** |
| Edge Cases | `tests/engine/test_edge_cases.py` | Inclusive window boundaries (`W*60` vs `W*60+1`), policy A9 unlisted field filtering, priority/codepoint tie-breaking, `CARD_TXN` missing built-ins, default `HOLD` capacity, default `DECLINE` no-freeze, parked duplicates, no-422 guarantee | **Passed** |

Command and observed output (`pytest tests/engine -v`):

```text
9 passed in 1.11s
```

### Additional Workstream Suites (Planned / In Progress)

- **Compiler unit tests & goldens (`tests/compiler/`, `scripts/eval_compiler.py`):** Owned by WS2 (`ws2-compiler` branch); not yet merged into `dev`.
- **Scenario night suite & HTTP runner (`tests/run_nights.py`, `tests/nights/C-*.json`, `D-*.json`, `B-*.json`):** Owned by WS3/WS2; not yet merged into `dev`.

---

## 9. Project Structure

```text
Watchtower/
├── app/
│   ├── __init__.py           Package marker
│   ├── main.py               FastAPI app, GET /health, POST /decide, raw-byte parser, error handlers
│   ├── validation.py         Stateless request/envelope/type/enum/timestamp/account validator
│   ├── session.py            SessionManager and per-session lock, seq buffer, gap timer, idempotency
│   ├── pipeline.py           7-step decision pipeline (money-in, freeze, funds, rules, capacity, apply)
│   ├── ledger.py             Integer-only balances, open holds, hourly capacity, freezes, verdicts
│   ├── history.py            Key-indexed append-only session event history
│   ├── features.py           Data-driven feature evaluators loaded from shared/keywords.json
│   ├── facts.py              event.<path> lookup (schema-aware) and 8 built-in fact calculators
│   ├── engine.py             Rule sorting, static fact collection, operator evaluation, decision combining
│   ├── policy.py             Named ambiguity switches (A1-A10) and timing budgets
│   ├── rules_loader.py       Env-driven compiler loader (COMPILER=stub|real) with safe timeout wrapper
│   └── compiler_stub.py      Exact-text Night 0 ruleset stub matching the frozen compiler contract
├── compiler/
│   └── __init__.py           Rule compiler package slot (WS2)
├── shared/
│   └── keywords.json         Frozen machine-readable registry of built-ins, features, and event fields
├── scripts/
│   └── .gitkeep              Compiler evaluation & CLI scripts directory (WS2)
├── tests/
│   ├── __init__.py           Test package marker
│   ├── engine/
│   │   ├── test_night0.py                End-to-end Night 0 replay with OOO wave [4, 3]
│   │   ├── test_engine_comprehensive.py  Full T1-T41, concurrency, ledger, and ordering suite
│   │   └── test_edge_cases.py            Window boundaries, A9, ties, defaults, parked duplicates
│   ├── compiler/
│   │   └── __init__.py       Compiler unit tests directory (WS2)
│   └── nights/
│       └── Night_0.json      Official practice night fixture
├── requirements.txt          Pinned dependencies
├── .python-version           Pinned runtime version (3.12.13)
├── .env.example              Safe environment variable template (no real secrets)
├── .gitignore                Excludes .env, secrets, local docs/, .venv/, caches
└── README.md                 Project documentation
```

---

## 10. Local Setup

### Prerequisites

- Python `3.12` (exact target: `3.12.13`)
- Git

### Install & Run

```powershell
# Clone the repository
git clone -b dev https://github.com/Israt-Jahan-Eshita/Watchtower.git
cd Watchtower

# Create and activate virtual environment (Windows PowerShell)
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1

# Install pinned packages
python -m pip install --upgrade pip
python -m pip install -r requirements.txt

# Copy environment template (never commit .env)
copy .env.example .env

# Run unit & Night 0 tests
pytest tests/engine -v

# Start the API (strictly 1 worker process)
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

*(On macOS/Linux, use `python3.12 -m venv .venv`, `source .venv/bin/activate`, and `cp .env.example .env`.)*

### Environment Variables

| Variable | Purpose | Required |
|---|---|---|
| `PORT` | HTTP listen port (set automatically by Render; default `8000` locally) | No |
| `COMPILER` | Selects rule compiler: `stub` (default) or `real` | No |
| `COMPILER_PRIMARY` | Primary provider for `compiler/` (`groq` or `gemini`) | Only when `COMPILER=real` |
| `GROQ_API_KEY` | Groq API key for natural-language condition compilation | Only when `COMPILER=real` |
| `GROQ_MODEL` | Groq model ID (verified in Groq Console) | Only when `COMPILER=real` |
| `GEMINI_API_KEY` | Gemini API key (or comma-separated pool for rotation) | Only when `COMPILER=real` |
| `GEMINI_MODEL` | Gemini model ID (verified in Google Studio console) | Only when `COMPILER=real` |

---

## 11. Deployment (Render)

Watchtower runs on Render's native Python web service (no Docker required):

| Setting | Value |
|---|---|
| Runtime | Python (reads `.python-version` = `3.12.13`; backup env `PYTHON_VERSION=3.12.13`) |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` |
| Health Check Path | `/health` |
| Environment Variables | Set `COMPILER=real` and provider keys directly in Render Dashboard (never in Git) |

**Reliability notes:**
- `--workers 1` is mandatory because session state lives in memory; multiple workers would split requests for the same `session_id` across processes.
- Free-tier instances spin down after 15 minutes of inactivity. Use an external HTTP pinger on `GET /health` every 5 minutes during the evaluation window to mitigate idle spin-downs, and turn Auto-Deploy off once the final commit is deployed.

---

## 12. Limitations & Trade-offs

- **In-memory state:** Session balances, holds, and history live in process RAM for minimum latency and zero external infrastructure overhead. A mid-night server restart or free-tier spin-down clears active session state.
- **External compiler quotas & latency:** When `COMPILER=real` is active, rule translation depends on external provider rate limits (RPM/TPM) and latency within the 5-second compilation budget. Text-hash caching, deterministic outcome parsing, and multi-provider/multi-key failover mitigate—but do not eliminate—upstream outages.
- **Stub compiler on current branch:** Until the `compiler/` package is merged from `ws2-compiler`, `COMPILER=stub` compiles only exact Night 0 rule texts and omits unknown enabled rules with a warning.

---

## 13. Engineering Workflow & External Services

- **Runtime external services:** None in the core engine (`app/`). When `COMPILER=real` is enabled, only the `compiler/` module contacts external language-model endpoints (Groq and Gemini) with English rule texts—never customer or transaction payloads.
- **Development workflow:** Specification review, architecture design, code implementation, and automated trap-list verification were carried out collaboratively by the team using modern developer coding assistants and verified deterministically against the Night 0 fixture and `pytest`.

---

## 14. Team

- `<Team Member 1>` — WS1 Engine (`app/`, `tests/engine/`, `shared/keywords.json`)
- `<Team Member 2>` — WS2 Rule Compiler (`compiler/`, `tests/compiler/`, `scripts/`)
- `<Team Member 3>` — WS3 QA, Scenario Runner & Deployment (`tests/run_nights.py`, `tests/nights/`, Render)

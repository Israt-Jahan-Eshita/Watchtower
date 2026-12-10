# Watchtower

Real-time fraud rule engine for the **Night Watch** problem (RUET CSE Fest 2K27 AI Hackathon).
It is one HTTPS service with two endpoints. It reads the bank's fraud rules in plain English, compiles them into rule JSON, and returns one deterministic decision for every banking event within the 8-second limit.

---

## 1. Submission

| Item | Value |
|---|---|
| Base URL | https://watchtower-8v7k.onrender.com |
| Repository | https://github.com/Israt-Jahan-Eshita/Watchtower |
| Health | `GET /health` → `200 {"status":"ok"}` |
| Decide | `POST /decide` → `200` decision body, or `400` / `409` `{"error":"<CODE>"}` |

```bash
curl -s https://watchtower-8v7k.onrender.com/health
# {"status":"ok"}

curl -s -X POST https://watchtower-8v7k.onrender.com/decide -H "Content-Type: application/json" -d '{
  "session_id": "S-014", "seq": 1, "type": "SESSION_START",
  "ts": "2026-12-10T22:30:00+06:00", "received_at": "2026-12-10T22:30:00+06:00",
  "config": {
    "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
    "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
    "accounts": [{"account_id": "A-113", "customer_id": "C-113", "balance": 80000}],
    "rules": {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
  }}'
# {"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}
```

### Note: fix made after the demo video

The video was recorded before this fix, so it is not shown there.

- **Problem:** a new rule text (for example "RTGS transfer of 25000 Taka or more: hold") took the whole 5 s compile budget on the primary model (`gemini-3.8-flash`, thinking by default). The fallback model never ran, so the rule was dropped and the transfer was approved by default.
- **Fix (commit `4fa6c6a`):**
  - While the fallback is still untried, one model call gets at most 60% of the time left.
  - A timeout now moves on to `gemini-3.5-flash-lite` instead of giving up.
  - `GEMINI_THINKING=minimal` keeps calls short.
  - Regression tests were added.
- **Result:** with the primary hanging, the same rule compiles through the fallback in about 2.8 s and the transfer is correctly `HOLD`.

---

## 2. Architecture

```mermaid
flowchart LR
    C[Grader] -->|HTTPS POST /decide| H[app/main.py<br/>raw bytes + JSON parse]
    H --> V[app/validation.py<br/>stateless 400 checks]
    V --> S[app/session.py<br/>per-session lock, seq buffer,<br/>gap timer, idempotency]
    S -->|SESSION_START / RULES_UPDATE| RL[app/rules_loader.py<br/>COMPILER=stub or real]
    RL --> CP[compiler/<br/>English rules to rule JSON]
    S -->|in-order event| P[app/pipeline.py<br/>decision pipeline]
    P --> F[app/features.py + app/facts.py<br/>shared/keywords.json]
    P --> E[app/engine.py + app/policy.py<br/>rule evaluation]
    P --> L[app/ledger.py + app/history.py<br/>balances, holds, freezes, history]
    CP --> E
    P --> R[JSON response]
```

The service has two parts:

- **Engine (`app/`)**: deterministic and fully local. It handles validation, ordering, idempotency, the ledger, features, built-ins and rule evaluation. It never calls the network.
- **Compiler (`compiler/`)**: turns the English rule texts of `SESSION_START` and `RULES_UPDATE` into the rule JSON the engine runs. Only rule texts reach it; event data, balances and memos never leave the service.

### 2.2 Per-Session Ordering & Idempotency State Flow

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

### 2.3 Rule Compilation

```mermaid
flowchart LR
    RS[Ruleset<br/>English rule texts] --> L0[Layer 0<br/>sha256 text cache<br/>+ precompiled Night 0]
    L0 -->|miss| L2[Layer 2<br/>one Gemini call per ruleset]
    L0 -->|miss| L1[Layer 1<br/>regex outcome parser<br/>decision, reason, freeze, stop]
    L2 --> L3[Layer 3<br/>deterministic validator]
    L1 --> L3
    L3 -->|rejected + time left| RT[Layer 4<br/>retry with validator feedback]
    RT --> L3
    L3 --> OUT[Compiled ruleset]
```

| Layer | Module | What it does |
|---|---|---|
| 0 | `compiler/cache.py`, `compiler/precompiled.json` | The same rule text is compiled only once per process. The Night 0 texts are preloaded. |
| 1 | `compiler/outcome.py` | Reads the decision, reason code, freeze and stop from the wording with fixed patterns. When it finds them, they override the model. |
| 2 | `compiler/llm.py`, `compiler/prompt.py` | Sends one call for every new rule in the ruleset. The prompt is built from `shared/keywords.json`, so it always matches the table the engine uses. |
| 3 | `compiler/validate.py`, `compiler/keywords.py` | Checks the schema, operators, value types and depth ≤ 5. Fact names must come from the keyword table. Every number and quoted string in the text must appear in the rule, and the outcome must agree with Layer 1. |
| 4 | `compiler/__init__.py` | Retries rejected rules once, sending the validator's errors as feedback. A rule that still fails is left out with a warning, so the answer is still `200 ACK` and never `422`. |

**Model and quota handling (`compiler/llm.py`, `compiler/ratelimit.py`):**
- The primary model is `gemini-3.8-flash`, with `gemini-3.5-flash-lite` as the fallback. Several API keys can be given, separated by commas.
- Each (model, key) pair has its own local limiter for requests per minute, tokens per minute and requests per day. The daily count resets at midnight Pacific time.
- A pair that is out of quota is skipped without an HTTP call. A pair that answers `429` is blocked for the rest of the minute, and the next key or model is tried.
- On `5xx`, empty answers or timeouts the call rotates to the next model.

**Time limits (`app/policy.py`):**
- Compilation gets 5.0 s, and `app/rules_loader.py` adds a hard stop at 5.5 s.
- Every request has an overall deadline of 7.2 s, so `/decide` always answers inside the grader's 8-second limit, even when the model provider hangs.

---

## 3. How the Hard Parts Work

- **Out-of-order delivery & gap timeout:** When `seq > next_seq`, the event is parked in `Session.parked` on an `asyncio.Future`. If no processor is running, a timer fires after `config.gap_timeout_ms` (1500 ms), marks unarrived predecessor `seq` numbers in `given_up`, advances `next_seq` to the lowest parked `seq`, and drains contiguous events in strict order. Arrived in-flight events (such as a compiling `RULES_UPDATE`) cancel the timer and are never timed out as missing.
- **Duplicates & stale events:** Every processed `seq` stores its canonical payload (with `received_at` excluded per policy `A4`) alongside its full first HTTP response. Replaying the exact same payload returns the exact stored response—even after rule updates or freezes. Replaying a different payload for a stored, in-flight, or parked `seq` returns `409 PAYLOAD_MISMATCH`. Late arrivals for given-up, skipped, or post-`SESSION_END` sequences return `409 STALE_SEQ`.
- **Money safety under concurrency:** All balance reads, rule evaluations, holds, debits, and credits for a session execute synchronously inside that session's `asyncio.Lock` with zero `await` points between reading and mutating a balance. All arithmetic uses Python `int`. Separate sessions have independent locks and never block each other.
- **Hold capacity & freeze:** Hold capacity is tracked per `(dhaka_date, dhaka_hour)` bucket from `event.ts` (`+06:00`). Only final `HOLD` decisions consume a slot, and capacity is never restored by verdicts. When capacity is exhausted, a `HOLD` becomes `APPROVE` with `reason_codes: ["HOLD_CAPACITY_EXCEEDED"]`, keeps `matched_rules` and `facts`, and debits normally. `FREEZE` triggers only when the final decision is `DECLINE` and a matched `DECLINE` rule specifies `freeze: true`; subsequent money-out events from that account decline at step 2, while money-in (`SALARY_CREDIT`, `REMITTANCE_IN`, and approved/captured `INTERNAL` credits) always credits.
- **Feature engine:** Loaded directly from `shared/keywords.json` into `app/features.py` with one generic evaluator per aggregation (`count`, `sum`, `max`, `distinct`, `latest_value`, `minutes_since`). History is indexed by `account_id`, `customer.id`, `card_id`, `device_id`, and `counterparty.account_id`. Windows use inclusive integer seconds `[t - W*60, t]`. Missing key on the current event returns `null` (never `0`). `distinct` compares `(type, value)` pairs so `1`, `"1"`, and `true` are distinct. `latest_value` inspects only the single latest matching event.
- **Rule engine:** Enabled rules are sorted by `(priority, id)` codepoint order. Reportable non-`event.*` facts are statically collected across **all** enabled rules (even rules after a `stop` rule or short-circuited branches). Every operator except `is_missing` evaluates to `False` on missing/null values or type mismatches (including `neq` and `not_in`). `contains_any` applies Unicode NFC normalization and lower-casing on both sides.
- **Strict data boundary:** The engine never makes outbound network calls and never passes customer profiles, account balances, memos, or transactions to any external provider. Free-text memos are treated strictly as opaque data.

---

## 4. Error Handling & Validation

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

## 5. Design Decisions & Ambiguity Policy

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

## 6. Project Structure

```text
Watchtower/
├── app/                      Engine (no network calls)
│   ├── main.py               FastAPI app: GET /health, POST /decide, raw-byte parser, error handlers
│   ├── validation.py         Stateless field, type, enum, timestamp and account validation
│   ├── session.py            Per-session lock, seq buffer, gap timer, idempotency store
│   ├── pipeline.py           Decision pipeline (money-in, freeze, funds, rules, capacity, apply)
│   ├── ledger.py             Integer balances, holds, hourly capacity, freezes, verdicts
│   ├── history.py            Key-indexed session event history
│   ├── features.py           Windowed features driven by shared/keywords.json
│   ├── facts.py              event.<path> lookup and built-in facts
│   ├── engine.py             Rule ordering, operators, decision combining
│   ├── policy.py             Ambiguity switches and time budgets
│   ├── rules_loader.py       COMPILER=stub|real loader with a hard timeout
│   └── compiler_stub.py      Night 0 stub compiler
├── compiler/                 English rules to rule JSON
│   ├── __init__.py           compile_ruleset: layers 0-4
│   ├── cache.py              Text-hash cache
│   ├── precompiled.json      Precompiled Night 0 rules
│   ├── outcome.py            Outcome parser (decision, reason, freeze, stop)
│   ├── prompt.py             System prompt and per-call message
│   ├── llm.py                Gemini calls, model and key failover
│   ├── ratelimit.py          Per (model, key) RPM / TPM / RPD limiter
│   ├── keywords.py           Keyword table index
│   └── validate.py           Deterministic rule validator
├── shared/keywords.json      Machine-readable keyword table (built-ins, features, event fields)
├── scripts/                  Local developer tools (compile CLI, playground, evaluation)
├── tests/                    Automated tests (pytest, no network)
├── render.yaml               Render blueprint
├── requirements.txt          Pinned dependencies
├── .python-version           Python 3.12.13
└── .env.example              Environment variable template (no secrets)
```

---

## 7. Run Locally

Requires Python 3.12.13. The commands below use [uv](https://docs.astral.sh/uv/) to get the exact version on every machine.

```bash
git clone https://github.com/Israt-Jahan-Eshita/Watchtower.git
cd Watchtower

uv python install 3.12.13
uv venv --python 3.12.13 .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
uv pip install -r requirements.txt

cp .env.example .env        # Windows: copy .env.example .env   (fill in GEMINI_API_KEY)

pytest tests -q             # offline: all model calls are mocked
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

Open `http://localhost:8000/docs` to try the endpoints.

### Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8000` | Listen port (set by Render) |
| `COMPILER` | `stub` | `real` compiles any rule text with Gemini; `stub` knows only the Night 0 texts |
| `COMPILER_PRIMARY` | `gemini` | Model provider |
| `GEMINI_API_KEY` | none | One key, or several separated by commas |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Primary model |
| `GEMINI_FALLBACK_MODEL` | `gemini-3.5-flash-lite` | Fallback model |
| `GEMINI_THINKING` | model default | Thinking level: `minimal` keeps compiles fast (set in `render.yaml`) |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | API base URL |
| `GEMINI_RPM` / `GEMINI_TPM` / `GEMINI_RPD` | `4` / `250000` / `500` | Local quota per (model, key) |

Keys live only in `.env` (git-ignored) or in the hosting dashboard. They are never committed and never logged.

---

## 8. Deploy on Render

The repository includes a `render.yaml` blueprint for the `main` branch.

1. In Render, choose **New → Blueprint** and select this repository. Render reads `render.yaml`.
2. When asked, enter `GEMINI_API_KEY`. The other variables are already set in the blueprint.
3. Deploy. Render then runs:

| Setting | Value |
|---|---|
| Runtime | Python 3.12.13 (`.python-version`, `PYTHON_VERSION`) |
| Build | `pip install -r requirements.txt` |
| Start | `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` |
| Health check | `/health` |

To set it up by hand instead, create a **Web Service** with the settings above and add the variables from section 7.

**Notes**
- Run exactly **one worker**. Session state lives in memory, so a second worker would split a night across two processes.
- A free instance sleeps after about 15 minutes idle. The grader waits up to 90 s for `/health` before the first night, which covers a cold start. A restart clears all in-memory sessions.
- Once the final commit is live, turn off auto-deploy so nothing redeploys during evaluation.

---

## 9. Limitations

- **In-memory state.** A restart during a night loses that night's sessions.
- **Model quota and latency.** New rule texts depend on the Gemini quota. The cache, the outcome parser, the validator and the model and key failover lower that risk but cannot remove it. A rule that cannot be compiled in time is left out, and the service still answers `200 ACK`.

---

## 10. Team

- `<Team Member 1>`
- `<Team Member 2>`
- `<Team Member 3>`
- `<Team Member 4>`

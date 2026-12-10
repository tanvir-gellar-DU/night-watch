# Night Watch: Real-Time Fraud Rule Engine

Submission for **BYTE CITY AI Hackathon, RUET CSE Fest 2K27 (Mission 01, Online Preliminary)**.

Night Watch is Byte City Bank's real-time rule engine. It receives every event of a simulated banking night, puts it back in order, keeps the bank's ledger, compiles the risk desk's **spoken-English fraud rules** into exact rules, and returns the one correct decision synchronously.

**Live service:** `https://night-watch-production-72ce2d9d.up.railway.app`

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Returns `{"status":"ok"}` |
| `POST` | `/decide` | One event as a JSON **body**, one decision back |
| `GET` | `/diag` | Connectivity check (whether keys are set, as booleans only, and Groq reachability) |

```bash
curl -s -X POST https://night-watch-production-72ce2d9d.up.railway.app/decide \
  -H "Content-Type: application/json" \
  -d '{"session_id":"DEMO-1","seq":1,"type":"SESSION_START","ts":"2026-12-10T22:00:00+06:00","received_at":"2026-12-10T22:00:00+06:00","config":{"night_start":"2026-12-10T22:00:00+06:00","night_end":"2026-12-11T04:00:00+06:00","hold_capacity_per_hour":5,"gap_timeout_ms":1500,"accounts":[{"account_id":"A-1","customer_id":"C-1","balance":80000}],"rules":{"version":"R-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[]}}}'
# -> {"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}
```

> The `/docs` (Swagger) page shows "No parameters" for `/decide` because the handler reads the raw body itself. That lets it return the spec's exact error codes (`MALFORMED_JSON`, `MISSING_FIELD`, …) instead of FastAPI's generic 422.

## Architecture

```
POST /decide
   │
   ├─ validation.py   400 MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE /
   │                  UNKNOWN_SESSION / UNKNOWN_ACCOUNT  (invalid events change no state)
   │
   ├─ engine.Session.submit   per-night sequencer
   │     • duplicate (same payload; received_at may differ) → exact stored first response
   │     • same seq, different payload → 409 PAYLOAD_MISMATCH
   │     • seq already given up → 409 STALE_SEQ
   │     • otherwise buffer; process strictly in seq order, one event at a time per night
   │     • missing seq → wait the gap timeout, then give it up
   │
   ├─ engine.Session.process   bank pipeline (Problem Statement §10.2)
   │     1 money in → credit · 2 frozen → DECLINE · 3 funds → DECLINE
   │     4 rule engine (strictest decision wins: DECLINE > HOLD > APPROVE)
   │     5 hold capacity per Dhaka clock hour · 6 FREEZE · 7 apply & store
   │
   └─ compiler.py   English rule text → exact rule (LLM)
```

### Rule compilation (`app/compiler.py`)
* The LLM gets the full **keyword table** and the desk's **wording conventions** (Rule Language §1.7), with worked examples.
* **Groq** `gpt-oss-120b` primary. Fallbacks: `gpt-oss-20b`, then `qwen3.8-27b`, then OpenRouter.
* **Majority vote:** each ruleset is compiled 3× in parallel; if the votes disagree, 2 more votes are cast and the majority wins.
* **Deterministic outcome parsing:** decision, reason, freeze and stop use fixed spec wording, so they are read directly from the text and override the LLM.
* **Validation and repair:** operators and value types are checked, conditions canonicalized, invented feature names mapped to the real feature of the same window, and anything not in the keyword table becomes `undefined.*`, which counts as **missing** as the spec requires.
* **Cache by exact text.** Compiling starts as soon as a `RULES_UPDATE` arrives, even before its turn. It never answers 422 (the expected answer is always the ACK); failed compiles keep retrying in the background.
* A spend guard drops to a single vote if the LLM cost approaches the budget.

### Facts and features (`app/keywords.py`, `app/engine.py`)
* Every feature in the keyword table is **table-driven**: event types, key (account, customer, card, device or payee), window (both ends included), whether the current event counts, aggregate (count, distinct, sum, max, minutes since, latest), and its empty value.
* Built-ins: `account.balance`, `txn.hour` (Dhaka), `txn.geo_is_home`, `txn.amount_pct_of_monthly_avg`, `counterparty.*`.
* Strict typing: booleans are not numbers; a missing fact or type mismatch makes a leaf false (including `neq` and `not_in`); `contains_any` uses NFC normalization and lower-casing.
* `facts` holds every graded keyword read by any enabled rule of the live ruleset (null when missing).

### Ledger
Available balance = opening + credits − approved debits − open holds. HOLD reserves the amount; an analyst's LEGIT captures it (and credits an INTERNAL receiver), FRAUD releases it. A FRAUD verdict on a transfer marks its payee `confirmed_fraud`. A freeze lasts for the rest of the night; incoming money is always credited.

### Organizer clarifications applied
* Several matched rules: the **strictest decision** wins (DECLINE > HOLD > APPROVE).
* `reason_codes` come only from matched rules whose decision is the winning one; `NONE` is dropped when other reasons exist.
* A duplicate may have a different `received_at`.

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export GROQ_API_KEY=...          # or GROK_API_KEY; OPENROUTER_API_KEY optional
.venv/bin/uvicorn app.main:app --port 8000 --workers 1   # single worker: state is in memory
```

## Tests

| Command | What it checks |
|---|---|
| `python -m tests.replay ../Night_Watch_Night_0.json --seed` | Night 0, every field, offline (seeded rules) |
| `python -m tests.replay ../Night_Watch_Night_0.json --url <URL>` | Night 0 against a live deployment (real LLM compile) |
| `python -m tests.edge` | Validation, duplicates, mismatch, gap/STALE_SEQ, 30-request rush, freeze, verdicts, hold capacity, INTERNAL, clarifications |
| `python -m tests.features` | 37 checks of feature and built-in semantics |
| `python -m tests.compile_cases` | LLM translation accuracy on tricky rule texts |
| `python -m tests.load <URL> 8` | Concurrent nights with fresh rules and rushes, latency |

Latest live results: Night 0 **7/7**; 8 concurrent nights **232/232** correct, max latency ≈ 2.3 s (limit 8 s).

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `GROQ_API_KEY` / `GROK_API_KEY` | – | Groq key (primary LLM) |
| `OPENROUTER_API_KEY` | – | Optional fallback provider |
| `MODELS` | gpt-oss-120b, gpt-oss-20b, qwen3.8-27b, OpenRouter | Model order |
| `VOTES` / `ESCALATE_VOTES` | 3 / 2 | Majority-vote sizes |
| `MAX_SPEND` | 2.4 | USD after which compilation drops to a single vote |
| `GAP_MIN` | 2.5 | Minimum seconds to wait for a missing seq |
| `EVENT_BUDGET` | 7.0 | Seconds an event may wait for rule compilation |

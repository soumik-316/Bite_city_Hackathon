# Night Watch

Real-time fraud rule engine for Byte City Bank, built for **BYTE CITY AI Hackathon — Mission 01 (RUET CSE Fest 2K27)**.

The grader streams simulated banking nights to this service. For every event it puts the night back in order,
keeps each account's balance, holds and freezes, reads the bank's fraud rules (written in plain English and
replaced mid-night), and returns the one correct decision synchronously.

## API

| Method | Path       | Purpose |
|--------|------------|---------|
| GET    | `/health`  | `{"status":"ok"}` |
| POST   | `/decide`  | One event in, one decision out (`APPROVE` / `HOLD` / `DECLINE` / `ACK`, or an error) |

Example response to a money-out event:

```json
{"decision": "HOLD", "reason_codes": ["ACCOUNT_TAKEOVER"], "matched_rules": ["R-ATO-03"], "actions": [],
 "balance_after": 65000,
 "facts": {"f.mins_since_sim_swap": 15, "counterparty.is_new": true, "f.out_count_10m": 0, "f.failed_logins_45m": 2},
 "explanation": "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: ..."}
```

## How it works

**1. Ordering and delivery problems** (`nw/engine.py`)
- Events of a night are processed strictly in `seq` order. An early arrival waits in a buffer; a missing event
  is given up after `gap_timeout_ms` (1500 ms), and a late copy of it then gets `409 STALE_SEQ`.
- A duplicate gets exactly its first answer back, even if the rules changed since; the same `seq` with a
  different payload gets `409 PAYLOAD_MISMATCH`.
- Each night has its own state and lock, so many nights run concurrently without interfering, and a rush of
  requests on one account is applied one by one in order.

**2. Validation** (`nw/validation.py`) — malformed JSON, missing/invalid fields, unknown type, session or
account return the `400` codes of the spec. An invalid event changes nothing and does not take its `seq`'s turn.

**3. Bank pipeline** (`nw/engine.py`) — money in is credited; money out goes through
frozen account → insufficient funds → rule engine → hold capacity per Dhaka hour → freeze → apply.
`HOLD` reserves the amount until an analyst verdict releases it (`FRAUD`) or captures it (`LEGIT`, which also
credits an internal payee). A `FRAUD` verdict on a transfer marks its payee as a confirmed fraudster.

**4. Facts and features** (`nw/features.py`) — the full keyword table: event fields, built-in facts and every
`f.*` feature (counts, distinct counts, sums, maxima, latest values, minutes since), computed from the night's
history with the exact window, key and "current event counts" rules. Undefined keywords are missing.

**5. Rule evaluation** (`nw/rules.py`) — strict types (booleans are not numbers), missing facts make every
operator false except `is_missing`, priority order with `id` tie-break, and `stop` rules.

**6. English → rule compilation** (`nw/compiler.py`, `nw/checks.py`, `nw/examples.py`)
- An LLM translates each rule text, using a prompt generated from the same keyword table the engine runs,
  plus worked examples of the desk's phrasing conventions.
- Every answer is checked against the text before it is used: the fixed outcome words ("hold it",
  "as mule activity", "freeze the account", "don't check any further rules") set the outcome directly, and every
  number and quoted value in the text must appear in the condition. Problems are sent back to the model to fix
  (up to 3 rounds within 6 s).
- A main model and a faster backup run in parallel; results are cached by text, and a ruleset's rules
  compile in parallel.
- Only rule texts are sent to the model, never event data such as customer memos.

## Run locally

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
.venv/bin/uvicorn nw.app:app --host 0.0.0.0 --port 8000
```

### Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `ANTHROPIC_API_KEY` | — | Key for Claude (default provider) |
| `NW_MODEL` | `claude-sonnet-5-5` | Main compile model |
| `NW_FAST_MODEL` | `claude-haiku-5-5` | Backup model run in parallel (empty to disable) |
| `NW_LLM_BASE_URL` | — | Use any OpenAI-compatible API instead (OpenAI, Groq, OpenRouter, Gemini, Ollama) |
| `NW_LLM_API_KEY` | — | Key for that API |
| `NW_COMPILE_DEADLINE` | `6.0` | Seconds allowed to compile one ruleset |
| `NW_422_ON_TOTAL_FAILURE` | `1` | Answer 422 only when no rule of a ruleset compiles |

Example with Groq:

```bash
export NW_LLM_BASE_URL=https://api.groq.com/openai/v1
export NW_LLM_API_KEY=...
export NW_MODEL=llama-3.3-70b-versatile
```

## Test

```bash
.venv/bin/python -m pytest                     # unit + Night 0 replay, LLM faked
.venv/bin/python tests/replay.py tests/data/Night_Watch_Night_0.json http://localhost:8000   # live server
```

## Deploy

- **Render:** connect the repo; `render.yaml` and the `Dockerfile` are picked up. Set `ANTHROPIC_API_KEY`
  (or the `NW_LLM_*` variables) in the dashboard. The health check is `/health`.
- **Any Docker host:** `docker build -t nightwatch . && docker run -p 8000:8000 -e ANTHROPIC_API_KEY=... nightwatch`
- **Heroku-style hosts:** `Procfile` is included.

## Project layout

```
nw/app.py          HTTP endpoints
nw/engine.py       sessions, ordering, idempotency, bank pipeline, analyst verdicts
nw/validation.py   request schema checks and error codes
nw/features.py     keyword table: features and built-in facts
nw/rules.py        condition evaluation and compiled-rule validation
nw/compiler.py     English rule text -> compiled rule (LLM)
nw/checks.py       deterministic checks on compiled rules
nw/examples.py     worked examples for the compiler prompt
tests/             unit tests, Night 0 replay, replay tool
```

## Design decisions where the spec is open

- **Several matching rules:** the strongest decision wins (`DECLINE` > `HOLD` > `APPROVE`); `reason_codes` lists
  the distinct non-`NONE` reasons of the matched rules in evaluation order, or `["NONE"]`.
- **A rule that cannot be compiled** is dropped and the ruleset is still acknowledged, because the expected
  answer is always `ACK` and a `422` would discard every other rule. `422` is returned only if no rule compiles.
- **Duplicates** are compared without `received_at`, which is network metadata.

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
  is given up after `gap_timeout_ms` (1500 ms) plus 1 s of slack for network delay under load (a late copy of a
  dropped event comes at least 4 s after its slot, so the slack never changes an answer), and a late copy of it
  then gets `409 STALE_SEQ`.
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
- A local grammar compiles recognised English clauses, including numeric amount comparisons. For other wording an LLM translates the rule text, using a prompt generated from the same keyword table the engine runs,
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
# Add GEMINI_API_KEYS to .env first (comma-separated).
.venv/bin/uvicorn nw.app:app --env-file .env --host 127.0.0.1 --port 8000
```

### Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `ANTHROPIC_API_KEY` | — | Key for Claude (default provider) |
| `NW_MODEL` | Gemini: `gemini-3.5-flash-lite` | Main compile model |
| `NW_FAST_MODEL` | `claude-haiku-5-5` | Backup model run in parallel (empty to disable) |
| `NW_LLM_BASE_URL` | — | Use any OpenAI-compatible API instead (OpenAI, Groq, OpenRouter, Gemini, Ollama) |
| `NW_LLM_API_KEY` | — | Key for that API |
| `NW_COMPILE_DEADLINE` | `6.8` | Seconds allowed for one compile attempt (rules not ready keep compiling in the background) |
| `GEMINI_API_KEYS` | — | Comma-separated keys for the Google Gemini endpoint |
| `GEMINI_KEY_MIN_INTERVAL` | `6` | Minimum seconds between requests on each key |

Example with Groq:

```bash
export NW_LLM_BASE_URL=https://api.groq.com/openai/v1
export NW_LLM_API_KEY=...
export NW_MODEL=llama-3.3-70b-versatile
```

## Test

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest                     # offline tests and Night 0 with the local parser
.venv/bin/python tests/replay.py tests/data/Night_Watch_Night_0.json http://localhost:8000   # live server
```

## Deploy

- **Render:** connect the repo; `render.yaml` and the `Dockerfile` are picked up. Set `GEMINI_API_KEYS`
  (or the `NW_LLM_*` variables) in the dashboard. The health check is `/health`.
- **Any Docker host:** `docker build -t nightwatch . && docker run -p 8000:8000 --env-file .env nightwatch`
- **Heroku-style hosts:** `Procfile` is included.

## Project layout

```
nw/app.py          HTTP endpoints
nw/engine.py       sessions, ordering, idempotency, bank pipeline, analyst verdicts
nw/validation.py   request schema checks and error codes
nw/features.py     keyword table: features and built-in facts
nw/rules.py        condition evaluation and compiled-rule validation
nw/compiler.py     compile, check and cache rules
nw/local_rules.py  deterministic parser for supported English clauses
nw/gemini.py       per-key pacing and shared quota cooldown
nw/checks.py       deterministic checks on compiled rules
nw/examples.py     worked examples for the compiler prompt
tests/             unit tests, Night 0 replay, replay tool
```

## Design decisions where the spec is open

- **Several matching rules:** the strongest decision wins (`DECLINE` > `HOLD` > `APPROVE`); `reason_codes` lists
  the distinct non-`NONE` reasons of the matched rules in evaluation order, or `["NONE"]`.
- **A rule that fails to compile does not sink its ruleset.** 422 is never the expected answer, so every
  SESSION_START and RULES_UPDATE is ACKed with the rules that compiled in time. On a RULES_UPDATE, a rule whose new
  text is not compiled yet keeps its previous version (same id) meanwhile. Missing rules keep being compiled in the
  background and are switched in as soon as they compile. A Gemini 429 cools down only the key that got it.
- **Duplicates** use the documented fields of each event. Unknown fields at any depth and `received_at` do not affect identity.

Gemini compiles uncached rules in groups of up to three per request. Validated translations are shared by concurrently arriving rulesets and reused from cache. On malformed model output, only unresolved rules need another request.

Run one worker per service instance. Sessions and duplicate responses live in process memory. A restart clears them. On Gemini HTTP 429 the pool pauses all keys for the retry interval. The compile deadline also covers waiting for an available key.

## Credits

The service uses FastAPI, Uvicorn, HTTPX and the Anthropic SDK. Gemini provides model-based rule compilation in the local configuration. OpenAI Codex assisted with implementation and verification. Night 0 and the Night Watch specification are provided by the contest organisers.

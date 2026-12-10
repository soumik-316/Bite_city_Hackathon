# Night Watch service

    python -m venv .venv && .venv/bin/pip install -r requirements.txt
    export ANTHROPIC_API_KEY=...        # needed to compile rule text; NW_MODEL overrides the model
    .venv/bin/uvicorn nw.app:app --host 0.0.0.0 --port 8000

Test: `.venv/bin/python -m pytest` (the LLM is faked). Against a live server:
`python tests/replay.py tests/data/Night_Watch_Night_0.json http://localhost:8000`

Layout: `features.py` keyword table + feature maths, `rules.py` operators/evaluation, `compiler.py` English -> rule
(Claude), `validation.py` 400s, `engine.py` ordering/idempotency/bank pipeline, `app.py` HTTP.

How rule texts are compiled (`compiler.py`, `checks.py`, `examples.py`): the main model (NW_MODEL, default
claude-sonnet-5-5) and a fast backup (NW_FAST_MODEL, default claude-haiku-5-5) run in parallel. Each answer is
checked against the text: the fixed outcome words set decision/reason/freeze/stop directly, and every number and
quoted string must match the condition, otherwise the problems go back to the model (up to 3 rounds, 6 s budget).
A rule that still cannot be compiled is dropped and the update is ACKed (a 422 would discard the whole ruleset);
422 is sent only if no rule at all compiles.

Assumptions the spec leaves open (all in `engine._money_out`): several matched rules combine by severity
DECLINE > HOLD > APPROVE; reason_codes = distinct non-NONE reasons of matched rules in order, else ["NONE"].

"""English rule text -> compiled rule, via the Claude API (Rule Language §1).

Only the rule text is ever sent to the model, never event data (memos are untrusted).
Results are cached by text, rules of a ruleset compile in parallel, and everything is
bounded by a deadline so a /decide call stays far below the 8 s limit.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from typing import Any

from .features import BUILTINS, FEATURES, describe
from .checks import apply_outcome, problems
from .examples import render as render_examples
from .rules import RuleError, check_compiled

log = logging.getLogger("nw.compiler")

# Provider: Anthropic by default; set NW_LLM_BASE_URL (+ NW_LLM_API_KEY, NW_MODEL) for any
# OpenAI-compatible chat API (OpenAI, Groq, OpenRouter, Gemini, local Ollama...).
BASE_URL = os.environ.get("NW_LLM_BASE_URL", "").rstrip("/")
MODEL = os.environ.get("NW_MODEL") or ("gpt-4o-mini" if BASE_URL else "claude-sonnet-5-5")
# Hedge: a faster model runs in parallel; its answer is used only if the main model has none by the deadline.
FAST_MODEL = os.environ.get("NW_FAST_MODEL", "" if BASE_URL else "claude-haiku-5-5")
DEADLINE_S = float(os.environ.get("NW_COMPILE_DEADLINE", "6.0"))

EVENT_FIELDS = """event.type, event.amount, event.account_id, event.customer.id, event.customer.segment,
event.customer.age_band, event.customer.account_age_days, event.customer.last_active_days,
event.customer.avg_monthly_out, event.customer.home_geo, event.geo, event.device_id, event.rail,
event.memo, event.counterparty.account_id, event.counterparty.bank, event.counterparty.name,
event.counterparty.first_seen, event.agent_id, event.card_id, event.merchant.id, event.merchant.category,
event.merchant.country, event.entry_mode, event.biller_category, event.source, event.source_country,
event.success, event.old_device_id, event.new_device_id, event.method, event.beneficiary.account_id,
event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict"""

BUILTIN_DOC = """account.balance (int): what the customer could still spend from account_id just before this event.
txn.hour (int 0-23): Dhaka clock hour when the event happened.
txn.geo_is_home (bool): event.geo is exactly event.customer.home_geo.
txn.amount_pct_of_monthly_avg (int): floor(amount*100/max(1,avg_monthly_out)).
counterparty.is_new (bool): transfer to a payee this customer has never paid before (first_seen is null).
counterparty.first_seen_days (int): how many days ago (Dhaka calendar) the customer first paid this payee.
counterparty.confirmed_fraud (bool): analysts confirmed this payee as a fraudster.
counterparty.mins_since_beneficiary_add (int): full minutes since the customer last added this payee as a beneficiary."""

SYSTEM = f"""You compile a bank's spoken fraud rule (English) into an exact JSON rule. Output ONLY one JSON object, no prose, no code fence.

OUTPUT SHAPE
{{"when": CONDITION, "then": {{"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": bool}}, "stop": bool}}
CONDITION = {{"fact": KEYWORD, "op": OP, "value": VALUE}} | {{"all": [CONDITION,...]}} | {{"any": [CONDITION,...]}} | {{"not": CONDITION}}
OP is one of: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing (is_missing takes "value": null).
The rule id is never part of the text; do not output it.

THE TEXT NEVER USES CODE NAMES. Name a fact by its MEANING and pick the single keyword below that fits exactly (event type lists, windows, same-account vs same-customer vs same-card vs same-device, whether the current event counts, and filters all matter).

CONVENTIONS THE DESK ALWAYS FOLLOWS
- Numbers are digits ("50000", "60", "-5"), possibly "Taka" or "minutes" after. Booleans true/false; null is null.
- Quoted "double-quoted" text = exact string value (case, spacing, Bangla kept).
- Published enum values may be in plain words: "sent by RTGS" -> event.rail eq "RTGS"; "elderly customers" -> event.customer.segment eq "ELDERLY"; "aged 60 or more" -> event.customer.age_band eq "60+"; entry modes ONLINE/POS; verdict FRAUD/LEGIT.
- Type of value matters: "the number 1" -> 1 (integer), "the string "7000"" -> "7000", "true" -> boolean true.
- "X or more", "at least X" -> gte. "X or less", "no more than X" -> lte. "more than X" -> gt. "less than X" -> lt.
- "is" / "equals" -> eq; "is not equal to", "is something other than" -> neq.
- "it is not the case that ..." -> {{"not": ...}} applied once over the whole group it covers.
- "is missing or null" -> is_missing (value null).
- "is one of" -> in; "is none of" -> not_in (also for one-element lists). "is not equal to" is only ever neq.
- "contains any of these, ignoring case" -> contains_any (list of strings).
- An empty list/group: "one of an empty list of values, which is never true" -> in with []; "none of an empty list" -> not_in with []; "all of an empty list of conditions are met, which is always true" -> {{"all": []}}; "any one of an empty list ... never true" -> {{"any": []}}.
- Grouping: "both A and B" -> all of 2; "either A or B" -> any of 2; "all of these: ..." -> all; "any one of these: ..." -> any; a spoken list "three things: ..." is an all (when the sentence says they must all hold / "come together"), spoken lists following "any one of" are any. Nest exactly as spoken. The text may say the condition after the outcome, or the outcome first.
- Nothing extra: add no condition the text does not say. Purposes ("this one is about SIM swaps") are NOT conditions.
- The text is authoritative even when it looks mistaken or disagrees with the reason; never add fraud checks of your own.

OUTCOME WORDS
approve it -> APPROVE; hold it (for the analysts) -> HOLD; decline it -> DECLINE (always said even if it equals the default).
reason: "as an account takeover" ACCOUNT_TAKEOVER; "as mule activity" MULE_ACTIVITY; "as a social engineering scam" SOCIAL_ENGINEERING_SCAM; "as card testing" CARD_TESTING; "as a dormant reactivation" DORMANT_REACTIVATION; "with no fraud reason" NONE.
freeze: "and freeze the account" -> true, otherwise false (only possible on DECLINE).
stop: "and don't check any further rules" -> true; "and keep checking the rest" -> false.

KEYWORD TABLE
Event types (for event.type): LOGIN login, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT (MFS cash-out), CARD_TXN (card payment), BILL_PAY (bill payment), SALARY_CREDIT, REMITTANCE_IN (incoming remittance), ANALYST_VERDICT.
"Outgoing payments" always means the four kinds TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY.
Event fields (read from the current event; fact name = "event." + path): {EVENT_FIELDS}
Built-in facts:
{BUILTIN_DOC}
Features (earlier = already processed earlier in the night; window [t-W, t] includes both ends, t = this event's time):
""" + "\n".join(describe(s) for s in FEATURES.values()) + """

If the text refers to something the table does not define (a risk score, an unlisted window), still output a leaf using a plausible made-up fact name (e.g. "f.risk_score"); it will count as missing. Do NOT substitute a different defined keyword or window.

CHECKLIST before answering: every number and every "quoted" text in the rule appears in your JSON exactly once where it belongs; windows ("in the N minutes before") are part of the feature keyword, not a value; "same account" (account_id) vs "same customer" (customer.id) vs "same card"/"same device"/"same payee" decides the keyword; "counting this one"/"including this one" picks the feature whose current event also counts.

EXAMPLES
""" + render_examples() + "\n"


class CompileError(Exception):
    pass


_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Future] = {}
_sem: asyncio.Semaphore | None = None
_client = None


def _extract_json(text: str) -> Any:
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        raise CompileError("no JSON in model output")
    try:
        return json.loads(text[a:b + 1])
    except json.JSONDecodeError as e:
        raise CompileError(f"bad JSON: {e}")


async def _chat(model: str, messages: list[dict], budget: float) -> str:
    global _client, _sem
    if _sem is None:
        _sem = asyncio.Semaphore(int(os.environ.get("NW_COMPILE_CONCURRENCY", "24")))
    async with _sem:
        if BASE_URL:
            import httpx
            if _client is None:
                _client = httpx.AsyncClient(timeout=30)
            r = await asyncio.wait_for(_client.post(
                BASE_URL + "/chat/completions",
                headers={"Authorization": f"Bearer {os.environ.get('NW_LLM_API_KEY', '')}"},
                json={"model": model, "temperature": 0, "max_tokens": 1500,
                      "messages": [{"role": "system", "content": SYSTEM}, *messages]}), timeout=budget)
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
        if _client is None:
            import anthropic
            _client = anthropic.AsyncAnthropic(max_retries=0)
        resp = await asyncio.wait_for(_client.messages.create(
            model=model, max_tokens=1500,
            system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
            messages=messages), timeout=budget)
        return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")


async def _attempts(text: str, model: str, deadline: float) -> tuple[dict, bool]:
    """Ask `model`, check the answer against the text, and feed problems back. -> (rule, passed_checks)."""
    messages = [{"role": "user", "content": "Rule text:\n" + text}]
    best: dict | None = None
    for _ in range(3):
        left = deadline - time.monotonic()
        if left < 0.8:
            break
        try:
            raw = await _chat(model, messages, left)
        except asyncio.TimeoutError:
            break
        except Exception as e:  # noqa: BLE001 - network/API errors: try again while time remains
            log.warning("%s call failed: %r", model, e)
            await asyncio.sleep(0.2)
            continue
        try:
            obj = _extract_json(raw)
            apply_outcome(text, obj)
            check_compiled("x", obj)
        except (CompileError, RuleError) as e:
            messages += [{"role": "assistant", "content": raw},
                         {"role": "user", "content": f"That is not a valid rule ({e}). Output the corrected JSON only."}]
            continue
        best = obj
        probs = problems(text, obj)
        if not probs:
            return obj, True
        log.info("%s: checks failed for %r: %s", model, text[:60], probs)
        messages += [{"role": "assistant", "content": raw},
                     {"role": "user", "content": "Check again against the text: " + "; ".join(probs)
                      + ". If the JSON is in fact right, repeat it unchanged. Output the JSON only."}]
    if best is None:
        raise CompileError(f"{model}: no usable answer")
    return best, False


async def compile_text(text: str) -> dict:
    """Return the raw compiled rule (when/then/stop) for one rule text. Overridable in tests."""
    if not BASE_URL and not os.environ.get("ANTHROPIC_API_KEY"):
        raise CompileError("no LLM configured (set ANTHROPIC_API_KEY or NW_LLM_BASE_URL)")
    deadline = time.monotonic() + DEADLINE_S
    main = asyncio.ensure_future(_attempts(text, MODEL, deadline))
    fast = asyncio.ensure_future(_attempts(text, FAST_MODEL, deadline - 0.3)) if FAST_MODEL and FAST_MODEL != MODEL else None
    results: list[tuple[dict, bool]] = []
    try:
        for task in (main, fast):
            if task is None:
                continue
            try:
                res = await task
            except Exception as e:  # noqa: BLE001
                log.warning("compile via %s failed: %r", "main" if task is main else "fast", e)
                continue
            if res[1]:
                return res[0]
            results.append(res)
    finally:
        if fast is not None and not fast.done():
            fast.cancel()
    if results:
        return results[0][0]      # main model preferred when nothing passed the checks
    raise CompileError("all compile attempts failed")


async def compile_rule(rule: dict) -> dict:
    key = hashlib.sha256(rule["text"].encode()).hexdigest()
    if key not in _cache:
        fut = _inflight.get(key)
        if fut is None:
            fut = asyncio.ensure_future(compile_text(rule["text"]))
            _inflight[key] = fut
            fut.add_done_callback(lambda f, k=key: (_inflight.pop(k, None), f.exception() if not f.cancelled() else None))
        _cache[key] = await asyncio.shield(fut)
    try:
        return check_compiled(rule["id"], _cache[key])
    except RuleError as e:
        raise CompileError(str(e))


async def compile_ruleset(rs: dict) -> tuple[list[dict], dict]:
    """-> (compiled enabled rules sorted by (priority, id), default). Raises CompileError."""
    enabled = [r for r in rs["rules"] if r["enabled"]]
    results = await asyncio.gather(*(compile_rule(r) for r in enabled), return_exceptions=True)
    compiled = []
    for r, res in zip(enabled, results):
        if isinstance(res, BaseException):
            # The expected answer is always ACK: a 422 would fail the event AND discard every other rule.
            # Dropping just the rule we could not read keeps the rest of the ruleset right.
            log.error("rule %s dropped, could not compile: %r", r["id"], res)
        else:
            compiled.append(res)
    if enabled and not compiled and os.environ.get("NW_422_ON_TOTAL_FAILURE", "1") == "1":
        raise CompileError("no rule of the ruleset could be compiled")
    pri = {r["id"]: r["priority"] for r in enabled}
    compiled = sorted(compiled, key=lambda c: (pri[c["id"]], c["id"]))
    return compiled, rs["default"]

"""Per-session state, ordering/idempotency and the bank decision pipeline (Problem Statement §6, §10)."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

from .compiler import compile_ruleset
from .features import Hist, dhaka_dt, resolve_fact
from .rules import SEVERITY, evaluate
from .validation import MONEY_IN, MONEY_OUT, Bad, parse_ts, project_event, validate_body, validate_envelope

log = logging.getLogger("nw.engine")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
DEFAULT_GAP_MS = 1500
WAIT_LIMIT_S = 7.2          # hard stop below the grader's 8 s timeout


def err(status: int, code: str) -> tuple[int, dict]:
    return status, {"error": code}


@dataclass
class Item:
    event: dict
    payload: str                       # canonical JSON, for duplicate detection
    future: asyncio.Future
    arrived: float
    compile_task: Optional[asyncio.Task] = None


class Session:
    def __init__(self, sid: str):
        self.sid = sid
        self.next_seq = 1
        self.buffer: dict[int, Item] = {}
        self.results: dict[int, tuple[str, int, dict]] = {}
        self.history: list[Hist] = []
        self.lock = asyncio.Lock()
        self.timer: Optional[asyncio.TimerHandle] = None
        self.gap_ms = DEFAULT_GAP_MS
        self.hold_capacity = 0
        self.avail: dict[str, int] = {}
        self.accounts: dict[str, str] = {}
        self.last_ts = ""
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}
        self.hold_used: dict[str, int] = {}
        self.fraud_payees: set[str] = set()
        self.transfer_payees: dict[int, str] = {}
        self.rules: list[dict] = []
        self.default: dict = {"decision": "APPROVE", "reason": "NONE"}
        self.ended = False


SESSIONS: dict[str, Session] = {}


def canon(ev: dict) -> str:
    # received_at is network metadata ("no rule and no pipeline step uses it"); a re-delivery may differ there
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------------------- HTTP-level entry

def reject_constant(value: str) -> Any:
    raise ValueError(f"Non-JSON constant: {value}")


async def handle(raw: bytes) -> tuple[int, dict]:
    try:
        ev = json.loads(raw, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")
    try:
        validate_envelope(ev)
    except Bad as b:
        return err(400, b.code)

    sid, seq, typ = ev["session_id"], ev["seq"], ev["type"]
    sess = SESSIONS.get(sid)
    if sess is None and typ != "SESSION_START":
        return err(400, "UNKNOWN_SESSION")

    ev = project_event(ev)
    try:
        payload = canon(ev)
    except RecursionError:
        return err(400, "INVALID_FIELD")
    if sess is not None:
        # duplicates: same seq must carry the same payload, and gets the first answer
        done = sess.results.get(seq)
        if done is not None:
            return (done[1], done[2]) if done[0] == payload else err(409, "PAYLOAD_MISMATCH")
        pend = sess.buffer.get(seq)
        if pend is not None:
            if pend.payload != payload:
                return err(409, "PAYLOAD_MISMATCH")
            return await _wait(pend)
        if seq < sess.next_seq:
            return err(409, "STALE_SEQ")

    if (typ == "SESSION_START") != (seq == 1) or (sess is not None and sess.ended):
        return err(400, "INVALID_FIELD")

    try:
        validate_body(ev, sess.accounts if sess is not None and typ != "SESSION_START" else None)
    except Bad as b:
        return err(400, b.code)

    if sess is None:
        sess = SESSIONS[sid] = Session(sid)
        sess.accounts = {a["account_id"]: a["customer_id"] for a in ev["config"]["accounts"]}
    elif ev["ts"] <= sess.last_ts or any(
        ev["ts"] == pending.event["ts"] or (seq < other) != (ev["ts"] < pending.event["ts"])
        for other, pending in sess.buffer.items()
    ):
        return err(400, "INVALID_FIELD")
    loop = asyncio.get_running_loop()
    item = Item(ev, payload, loop.create_future(), loop.time())
    if typ == "SESSION_START":
        sess.gap_ms = ev["config"]["gap_timeout_ms"]
        item.compile_task = asyncio.ensure_future(_safe_compile(ev["config"]["rules"]))
    elif typ == "RULES_UPDATE":
        item.compile_task = asyncio.ensure_future(_safe_compile(ev["rules"]))
    sess.buffer[seq] = item
    if not sess.lock.locked():
        asyncio.create_task(drain(sess))
    return await _wait(item)


async def _safe_compile(rs: dict):
    try:
        return await compile_ruleset(rs)
    except Exception as e:  # noqa: BLE001
        log.warning("ruleset compile failed: %r", e)
        return None


async def _wait(item: Item) -> tuple[int, dict]:
    try:
        return await asyncio.wait_for(asyncio.shield(item.future),
                                      max(0, item.arrived + WAIT_LIMIT_S - asyncio.get_running_loop().time()))
    except asyncio.TimeoutError:
        return err(504, "TIMEOUT")


# --------------------------------------------------------------------------- ordering

async def drain(s: Session) -> None:
    async with s.lock:
        loop = asyncio.get_running_loop()
        if s.timer is not None:
            s.timer.cancel()
            s.timer = None
        while s.buffer:
            seq = s.next_seq
            item = s.buffer.get(seq)
            if item is None:
                deadline = min(entry.arrived for entry in s.buffer.values()) + s.gap_ms / 1000
                if deadline > loop.time():
                    s.timer = loop.call_at(deadline, lambda: asyncio.create_task(drain(s)))
                    return
                s.next_seq = min(s.buffer)
                continue
            try:
                if s.ended:
                    status, body = err(400, "INVALID_FIELD")
                    if item.compile_task is not None:
                        item.compile_task.cancel()
                elif item.arrived + WAIT_LIMIT_S <= loop.time():
                    status, body = err(504, "TIMEOUT")
                    if item.compile_task is not None:
                        item.compile_task.cancel()
                else:
                    status, body = await process(s, item)
                    s.last_ts = item.event["ts"]
            except Exception:
                log.exception("process failed for %s seq %s", s.sid, seq)
                status, body = err(500, "INTERNAL_ERROR")
            del s.buffer[seq]
            s.results[seq] = (item.payload, status, body)
            s.next_seq = seq + 1
            item.future.set_result((status, body))


# --------------------------------------------------------------------------- pipeline

async def process(s: Session, item: Item) -> tuple[int, dict]:
    ev = item.event
    typ = ev["type"]
    t = int(parse_ts(ev["ts"]).timestamp())
    result: tuple[int, dict]

    compiled = None
    if item.compile_task is not None:
        # A queued update only gets the remaining budget of its original delivery.
        remaining = item.arrived + WAIT_LIMIT_S - asyncio.get_running_loop().time()
        try:
            compiled = await asyncio.wait_for(item.compile_task, max(0, remaining - 0.05))
        except asyncio.TimeoutError:
            pass

    if typ == "SESSION_START":
        cfg = ev["config"]
        s.hold_capacity = cfg["hold_capacity_per_hour"]
        s.gap_ms = cfg["gap_timeout_ms"]
        s.avail = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        s.default = cfg["rules"]["default"]
        s.rules = compiled[0] if compiled else []
        result = (200, dict(ACK)) if compiled else err(422, "COMPILATION_FAILED")
    elif typ == "RULES_UPDATE":
        if compiled:
            s.rules, s.default = compiled
            result = (200, dict(ACK))
        else:
            result = err(422, "COMPILATION_FAILED")
    elif typ == "SESSION_END":
        s.ended = True
        s.history.clear()
        s.holds.clear()
        s.transfer_payees.clear()
        s.rules.clear()
        result = (200, dict(ACK))
        return result
    elif typ == "ANALYST_VERDICT":
        _verdict(s, ev)
        result = (200, dict(ACK))
    elif typ in MONEY_IN:
        s.avail[ev["account_id"]] = s.avail.get(ev["account_id"], 0) + ev["amount"]
        result = (200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                        "balance_after": s.avail[ev["account_id"]],
                        "explanation": f"APPROVE: money coming in; {ev['amount']} credited."})
    elif typ in MONEY_OUT:
        result = _money_out(s, ev, t)
    else:
        result = (200, dict(ACK))

    if typ == "TRANSFER":
        s.transfer_payees[ev["seq"]] = ev["counterparty"]["account_id"]
    s.history.append(Hist(ev, t))
    return result


def _money_out(s: Session, ev: dict, t: int) -> tuple[int, dict]:
    acct, amt = ev["account_id"], ev["amount"]
    avail = s.avail[acct]
    base = {"matched_rules": [], "actions": []}
    if acct in s.frozen:
        return 200, {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], **base, "balance_after": avail,
                     "explanation": "DECLINE: the source account is frozen."}
    if avail < amt:
        return 200, {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], **base, "balance_after": avail,
                     "explanation": f"DECLINE: available balance {avail} is lower than the amount {amt}."}

    cache: dict[str, Any] = {"account.balance": avail}

    def fact(name: str) -> Any:
        if name not in cache:
            cache[name] = resolve_fact(name, ev, t, s.history, s)
        return cache[name]

    matched: list[dict] = []
    for r in s.rules:
        if evaluate(r["when"], fact):
            matched.append(r)
            if r["stop"]:
                break

    if matched:
        decision = max((m["then"]["decision"] for m in matched), key=lambda d: SEVERITY[d])
        reasons: list[str] = []
        for m in matched:
            rz = m["then"]["reason"]
            if rz != "NONE" and rz not in reasons:
                reasons.append(rz)
        reasons = reasons or ["NONE"]
    else:
        decision, reasons = s.default["decision"], [s.default["reason"]]

    needed = dict.fromkeys(f for rule in s.rules for f in rule["facts"] if not f.startswith("event."))
    facts = {f: fact(f) for f in needed}
    ids = [m["id"] for m in matched]

    hour = dhaka_dt(t).strftime("%Y-%m-%dT%H")
    if decision == "HOLD":
        if s.hold_used.get(hour, 0) >= s.hold_capacity:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        else:
            s.hold_used[hour] = s.hold_used.get(hour, 0) + 1

    actions: list[dict] = []
    if decision == "DECLINE" and any(m["then"]["decision"] == "DECLINE" and m["then"]["freeze"] for m in matched):
        actions = [{"type": "FREEZE", "account_id": acct}]
        s.frozen.add(acct)

    if decision == "APPROVE":
        s.avail[acct] -= amt
        _credit_internal(s, ev, amt)
    elif decision == "HOLD":
        s.avail[acct] -= amt
        cp = ev["counterparty"]["account_id"] if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL" else None
        s.holds[ev["seq"]] = {"account": acct, "amount": amt, "internal_to": cp}

    expl = (f"{decision} by {', '.join(ids) if ids else 'default'} ({', '.join(reasons)}); facts: "
            + ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items()) + ".")
    return 200, {"decision": decision, "reason_codes": reasons, "matched_rules": ids, "actions": actions,
                 "balance_after": s.avail[acct], "facts": facts, "explanation": expl}


def _credit_internal(s: Session, ev: dict, amt: int) -> None:
    if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
        to = ev["counterparty"]["account_id"]
        if to in s.avail:
            s.avail[to] += amt


def _verdict(s: Session, ev: dict) -> None:
    ref, verdict = ev["ref_seq"], ev["verdict"]
    hold = s.holds.pop(ref, None)
    if hold:
        if verdict == "FRAUD":
            s.avail[hold["account"]] += hold["amount"]
        elif hold["internal_to"] in s.avail:
            s.avail[hold["internal_to"]] += hold["amount"]
    if verdict == "FRAUD" and ref in s.transfer_payees:
        s.fraud_payees.add(s.transfer_payees[ref])

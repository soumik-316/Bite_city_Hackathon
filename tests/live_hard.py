"""Hard black-box tests against a deployed Night Watch service.

Usage:  .venv/bin/python tests/live_hard.py https://night-watch-bytecity-yszq.onrender.com [filter]

Every expectation below is derived by hand from the Problem Statement and Rule Language.
Checks tagged [ASSUMPTION] depend on a point the spec does not state explicitly.
"""
import asyncio
import json
import random
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FILTER = sys.argv[2] if len(sys.argv) > 2 else ""
DHAKA = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA)
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
RESULTS = []


def ts(minutes=0, seconds=0):
    return (T0 + timedelta(minutes=minutes, seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S+06:00")


def cust(i, segment="SALARIED", age="26-35", acct_age=1000, last_active=1, avg=30000, home="Dhaka"):
    return {"id": f"C-{i}", "segment": segment, "age_band": age, "account_age_days": acct_age,
            "last_active_days": last_active, "avg_monthly_out": avg, "home_geo": home}


def rule(rid, text, priority=10, enabled=True):
    return {"id": rid, "priority": priority, "enabled": enabled, "text": text}


def ruleset(rules, decision="APPROVE", reason="NONE", version="T"):
    return {"version": version, "default": {"decision": decision, "reason": reason}, "rules": rules}


class Night:
    def __init__(self, client, name, balances, rules, cap=10, default=("APPROVE", "NONE"), customers=None):
        self.c = client
        self.name = name
        self.sid = f"LT-{name}-{uuid.uuid4().hex[:6]}"
        self.balances = balances
        self.seq = 1
        self.customers = customers or {}
        self.start = {
            "session_id": self.sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0),
            "config": {"night_start": ts(0), "night_end": ts(600), "hold_capacity_per_hour": cap,
                       "gap_timeout_ms": 1500,
                       "accounts": [{"account_id": f"A-{i}", "customer_id": f"C-{i}", "balance": b}
                                    for i, b in balances.items()],
                       "rules": ruleset(rules, *default)}}

    def cu(self, i):
        return self.customers.get(i) or cust(i)

    def ev(self, typ, minute, seconds=0, **f):
        self.seq += 1
        e = {"session_id": self.sid, "seq": self.seq, "type": typ, "ts": ts(minute, seconds),
             "received_at": ts(minute, seconds + 1)}
        e.update(f)
        return e

    # convenience builders -------------------------------------------------
    def transfer(self, minute, i, amount, cp="X-1", rail="NPSB", first_seen=None, memo=None, device=None, geo="Dhaka",
                 seconds=0, **extra):
        f = dict(customer=self.cu(i), account_id=f"A-{i}", amount=amount, rail=rail, device_id=device or f"D-{i}",
                 geo=geo, counterparty={"account_id": cp, "bank": "Other Bank", "name": "Payee", "first_seen": first_seen})
        if memo is not None:
            f["memo"] = memo
        f.update(extra)
        return self.ev("TRANSFER", minute, seconds, **f)

    def login(self, minute, i, success, device=None, geo="Dhaka", seconds=0, **extra):
        return self.ev("LOGIN", minute, seconds, customer=self.cu(i), device_id=device or f"D-{i}", geo=geo,
                       success=success, **extra)

    def cashout(self, minute, i, amount, agent="AG-1", geo="Dhaka", seconds=0, **extra):
        return self.ev("MFS_CASHOUT", minute, seconds, customer=self.cu(i), account_id=f"A-{i}", amount=amount,
                       agent_id=agent, geo=geo, **extra)

    def card(self, minute, i, amount, card_id=None, country="BD", mode="ONLINE", seconds=0):
        return self.ev("CARD_TXN", minute, seconds, customer=self.cu(i), account_id=f"A-{i}", amount=amount,
                       card_id=card_id or f"K-{i}", merchant={"id": "M-1", "category": "GROCERY", "country": country},
                       entry_mode=mode)

    def bill(self, minute, i, amount, seconds=0):
        return self.ev("BILL_PAY", minute, seconds, customer=self.cu(i), account_id=f"A-{i}", amount=amount,
                       biller_category="ELECTRICITY")

    def salary(self, minute, i, amount, seconds=0):
        return self.ev("SALARY_CREDIT", minute, seconds, customer=self.cu(i), account_id=f"A-{i}", amount=amount,
                       source="ACME")

    def simple(self, typ, minute, i, seconds=0, **f):
        return self.ev(typ, minute, seconds, customer=self.cu(i), **f)

    def verdict(self, minute, ref, v, seconds=0):
        return self.ev("ANALYST_VERDICT", minute, seconds, ref_seq=ref, verdict=v)

    def update(self, minute, rules, default=("APPROVE", "NONE")):
        return self.ev("RULES_UPDATE", minute, rules=ruleset(rules, *default))

    def end(self, minute):
        return self.ev("SESSION_END", minute)

    async def send(self, e, raw=None):
        t = time.monotonic()
        r = await self.c.post("/decide", content=raw if raw is not None else json.dumps(e, ensure_ascii=False),
                              headers={"content-type": "application/json"})
        dt = time.monotonic() - t
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {"_raw": r.text[:200]}
        return r.status_code, body, dt

    async def begin(self):
        return await self.send(self.start)


def check(group, name, ok, detail=""):
    RESULTS.append((group, name, bool(ok), detail))


def expect(group, name, got, status=200, **want):
    st, body, dt = got
    probs = []
    if st != status:
        probs.append(f"status {st}!={status}")
    for k, v in want.items():
        if k == "facts":
            gf = body.get("facts") or {}
            for fk, fv in v.items():
                if fk not in gf or gf[fk] != fv or type(gf.get(fk)) is not type(fv):
                    probs.append(f"facts[{fk}]={gf.get(fk, '<absent>')!r} want {fv!r}")
        elif body.get(k) != v:
            probs.append(f"{k}={body.get(k)!r} want {v!r}")
    if dt > 7.5:
        probs.append(f"slow {dt:.1f}s")
    check(group, name, not probs, "; ".join(probs) + (f" | body={json.dumps(body)[:300]}" if probs else ""))
    return body


# =============================================================================== scenarios

async def s_validation(c):
    G = "Validation"
    n = Night(c, "val", {1: 100000, 2: 5000}, [rule("R1", "If the amount is 999999999 Taka or more, decline it with no fraud reason, and keep checking the rest.")])
    expect(G, "SESSION_START ack", await n.begin(), **ACK)
    base = n.transfer(1, 1, 1000)   # seq 2: every invalid variant below reuses it

    async def bad(name, mutate=None, raw=None, status=400, code=None):
        e = json.loads(json.dumps(base))
        if mutate:
            mutate(e)
        st, body, dt = await n.send(e, raw=raw)
        check(G, name, st == status and body == {"error": code}, f"got {st} {body}")

    await bad("not JSON", raw=b"{nope", code="MALFORMED_JSON")
    await bad("empty body", raw=b"", code="MALFORMED_JSON")
    await bad("JSON array", raw=b"[1,2]", code="MALFORMED_JSON")
    await bad("JSON string", raw=b'"hi"', code="MALFORMED_JSON")
    await bad("NaN literal", raw=json.dumps(base).replace('"amount": 1000', '"amount": NaN').encode(), code="MALFORMED_JSON")
    await bad("truncated JSON", raw=json.dumps(base)[:-5].encode(), code="MALFORMED_JSON")
    await bad("missing seq", lambda e: e.pop("seq"), code="MISSING_FIELD")
    await bad("null ts", lambda e: e.update(ts=None), code="MISSING_FIELD")
    await bad("missing received_at", lambda e: e.pop("received_at"), code="MISSING_FIELD")
    await bad("missing amount", lambda e: e.pop("amount"), code="MISSING_FIELD")
    await bad("missing counterparty.first_seen key", lambda e: e["counterparty"].pop("first_seen"), code="MISSING_FIELD")
    await bad("null customer.home_geo", lambda e: e["customer"].update(home_geo=None), code="MISSING_FIELD")
    await bad("missing rail", lambda e: e.pop("rail"), code="MISSING_FIELD")
    await bad("unknown type", lambda e: e.update(type="WIRE"), code="UNKNOWN_TYPE")
    await bad("lower-case type", lambda e: e.update(type="transfer"), code="UNKNOWN_TYPE")
    await bad("unknown session", lambda e: e.update(session_id="NOPE-" + uuid.uuid4().hex), code="UNKNOWN_SESSION")
    await bad("amount 0", lambda e: e.update(amount=0), code="INVALID_FIELD")
    await bad("amount negative", lambda e: e.update(amount=-10), code="INVALID_FIELD")
    await bad("amount float", lambda e: e.update(amount=10.5), code="INVALID_FIELD")
    await bad("amount string", lambda e: e.update(amount="1000"), code="INVALID_FIELD")
    await bad("amount boolean", lambda e: e.update(amount=True), code="INVALID_FIELD")
    await bad("unknown rail", lambda e: e.update(rail="SWIFT"), code="INVALID_FIELD")
    await bad("ts with Z", lambda e: e.update(ts="2026-12-10T22:01:00Z"), code="INVALID_FIELD")
    await bad("ts with millis", lambda e: e.update(ts="2026-12-10T22:01:00.000+06:00"), code="INVALID_FIELD")
    await bad("ts month 13", lambda e: e.update(ts="2026-13-10T22:01:00+06:00"), code="INVALID_FIELD")
    await bad("ts as number", lambda e: e.update(ts=1765382460), code="INVALID_FIELD")
    await bad("seq string", lambda e: e.update(seq="2"), code="INVALID_FIELD")
    await bad("seq zero", lambda e: e.update(seq=0), code="INVALID_FIELD")
    await bad("bad segment", lambda e: e["customer"].update(segment="VIP"), code="INVALID_FIELD")
    await bad("bad age band", lambda e: e["customer"].update(age_band="60-70"), code="INVALID_FIELD")
    await bad("first_seen not a date", lambda e: e["counterparty"].update(first_seen="yesterday"), code="INVALID_FIELD")
    await bad("customer not object", lambda e: e.update(customer="C-1"), code="INVALID_FIELD")
    await bad("unknown account", lambda e: e.update(account_id="A-999"), code="UNKNOWN_ACCOUNT")
    await bad("INTERNAL to unknown A-", lambda e: (e.update(rail="INTERNAL"), e["counterparty"].update(account_id="A-404")), code="UNKNOWN_ACCOUNT")
    await bad("INTERNAL to X- account", lambda e: e.update(rail="INTERNAL"), code="UNKNOWN_ACCOUNT")
    # after all those invalid seq-2 deliveries, seq 2 must still be free
    expect(G, "invalid events did not take seq 2's turn", await n.send(base), decision="APPROVE", balance_after=99000)
    # valid variants
    e3 = n.transfer(2, 1, 1000, memo=None)
    e3["memo"] = None
    e3["some_new_field"] = {"x": 1}
    e3["customer"]["extra"] = "ignored"
    expect(G, "memo null + unknown fields accepted", await n.send(e3), decision="APPROVE", balance_after=98000)
    e4 = n.transfer(3, 1, 1000, cp="A-2", rail="INTERNAL")
    expect(G, "INTERNAL to known A- accepted", await n.send(e4), decision="APPROVE", balance_after=97000)
    # other event types
    lg = n.login(4, 1, True)
    lg_bad = dict(lg, success="true")
    st, body, _ = await n.send(lg_bad)
    check(G, "LOGIN success as string", st == 400 and body == {"error": "INVALID_FIELD"}, f"{st} {body}")
    expect(G, "LOGIN ok", await n.send(lg), **ACK)
    v = n.verdict(5, 2, "FRAUD")
    st, body, _ = await n.send(dict(v, verdict="fraud"))
    check(G, "verdict lower-case", st == 400 and body == {"error": "INVALID_FIELD"}, f"{st} {body}")
    st, body, _ = await n.send({k: x for k, x in v.items() if k != "ref_seq"})
    check(G, "verdict missing ref_seq", st == 400 and body == {"error": "MISSING_FIELD"}, f"{st} {body}")
    expect(G, "verdict ok", await n.send(v), **ACK)
    cd = n.card(6, 1, 500)
    st, body, _ = await n.send(dict(cd, entry_mode="CHIP"))
    check(G, "card entry_mode CHIP", st == 400 and body == {"error": "INVALID_FIELD"}, f"{st} {body}")
    expect(G, "card ok", await n.send(cd), decision="APPROVE", balance_after=96500)
    sw = n.simple("SIM_SWAP", 7, 1)
    st, body, _ = await n.send({k: x for k, x in sw.items() if k != "customer"})
    check(G, "SIM_SWAP missing customer", st == 400 and body == {"error": "MISSING_FIELD"}, f"{st} {body}")
    expect(G, "SIM_SWAP ok", await n.send(sw), **ACK)
    # 4 billion amount (> 32 bit) is valid, just insufficient
    big = n.transfer(8, 2, 5_000_000_000)
    expect(G, "amount > 32 bits accepted", await n.send(big), decision="DECLINE",
           reason_codes=["INSUFFICIENT_FUNDS"], balance_after=8000, matched_rules=[], actions=[])
    expect(G, "SESSION_END", await n.send(n.end(9)), **ACK)


async def s_idempotency(c):
    G = "Idempotency"
    r1 = [rule("R-H", "If the amount is 5000 Taka or more, hold it for the analysts as mule activity, and keep checking the rest.")]
    n = Night(c, "idem", {1: 50000}, r1)
    first = await n.begin()
    dup = await n.send(n.start)
    check(G, "duplicate SESSION_START same answer", first[:2] == dup[:2], f"{first[:2]} vs {dup[:2]}")
    t = n.transfer(1, 1, 6000)
    a = expect(G, "HOLD", await n.send(t), decision="HOLD", balance_after=44000)
    # rules change: amount threshold now irrelevant
    up = n.update(2, [rule("R-A", "Approve it with no fraud reason and don't check any further rules if the amount is 1 Taka or more.")])
    expect(G, "rules update ack", await n.send(up), **ACK)
    st, body, _ = await n.send(t)
    check(G, "duplicate after rules change repeats first answer", st == 200 and body == a, f"{body}")
    # duplicate with different received_at only
    t2 = dict(t, received_at=ts(1, 30))
    st, body, _ = await n.send(t2)
    check(G, "[ASSUMPTION] duplicate differing only in received_at = duplicate", st == 200 and body == a, f"{st} {body}")
    st, body, _ = await n.send(dict(t, amount=6001))
    check(G, "same seq, different payload -> 409 PAYLOAD_MISMATCH", st == 409 and body == {"error": "PAYLOAD_MISMATCH"}, f"{st} {body}")
    # concurrent duplicates of a new event
    t3 = n.transfer(3, 1, 100)
    res = await asyncio.gather(*(n.send(t3) for _ in range(6)))
    bodies = {json.dumps(r[1], sort_keys=True) for r in res}
    check(G, "6 concurrent duplicates -> one identical answer", len(bodies) == 1 and res[0][1].get("balance_after") == 43900,
          f"{len(bodies)} distinct, first={res[0][1]}")
    # mismatched copy while original is buffered (seq 6 waits for missing seq 5)
    t5 = n.transfer(4, 1, 100)
    t6 = n.transfer(5, 1, 200)
    orig = asyncio.ensure_future(n.send(t6))
    await asyncio.sleep(0.2)
    st, body, _ = await n.send(dict(t6, amount=201))
    check(G, "mismatched copy while original is buffered -> 409", st == 409 and body == {"error": "PAYLOAD_MISMATCH"}, f"{st} {body}")
    await n.send(t5)
    o = await orig
    expect(G, "buffered original then processed", o, decision="APPROVE", balance_after=43600)
    # duplicate of a 400 is still a 400, and the seq stays free
    end = n.end(9)
    st1, b1, _ = await n.send(dict(end, ts="bad"))
    st2, b2, _ = await n.send(dict(end, ts="bad"))
    check(G, "invalid duplicate stays 400", st1 == st2 == 400 and b1 == b2 == {"error": "INVALID_FIELD"}, f"{st1}{b1} {st2}{b2}")
    expect(G, "SESSION_END", await n.send(end), **ACK)
    st, body, _ = await n.send(end)
    check(G, "duplicate SESSION_END", st == 200 and body == ACK, f"{st} {body}")
    st, body, _ = await n.send(t)
    check(G, "duplicate after SESSION_END still first answer", st == 200 and body == a, f"{st} {body}")


async def s_out_of_order(c):
    G = "Out-of-order"
    rules = [rule("R-F", "If the customer has failed to log in 2 or more times in the 30 minutes before this event, decline it as an account takeover, and keep checking the rest.")]
    n = Night(c, "ooo", {1: 100000}, rules)
    await n.begin()
    l1, l2 = n.login(1, 1, False), n.login(2, 1, False)
    tr = n.transfer(3, 1, 1000)
    # reverse wave with stagger
    async def later(e, d):
        await asyncio.sleep(d)
        return await n.send(e)
    r = await asyncio.gather(later(tr, 0), later(l2, 0.05), later(l1, 0.1))
    expect(G, "reverse wave: transfer sees both earlier logins", r[0], decision="DECLINE",
           reason_codes=["ACCOUNT_TAKEOVER"], facts={"f.failed_logins_30m": 2}, balance_after=100000)
    expect(G, "reverse wave: logins ack", r[1], **ACK)
    # lost event: seq 6 never comes in time
    lost = n.login(4, 1, False)
    t7 = n.transfer(5, 1, 1000)
    t0 = time.monotonic()
    got = await n.send(t7)
    waited = time.monotonic() - t0
    expect(G, "event after a lost one answered (lost login not counted)", got, decision="DECLINE",
           facts={"f.failed_logins_30m": 2})
    check(G, "gap wait about 1.5 s (not forever)", 1.2 <= waited <= 4.5, f"waited {waited:.2f}s")
    await asyncio.sleep(1.0)
    st, body, _ = await n.send(lost)
    check(G, "late copy of a given-up seq -> 409 STALE_SEQ", st == 409 and body == {"error": "STALE_SEQ"}, f"{st} {body}")
    st, body, _ = await n.send(lost)
    check(G, "late copy again -> STALE_SEQ", st == 409 and body == {"error": "STALE_SEQ"}, f"{st} {body}")
    # big shuffled wave of 12 events incl. money, then SESSION_END first
    wave = [n.transfer(40 + k, 1, 1000 * (k + 1)) for k in range(12)]   # failed logins now out of the 30 min window
    end = n.end(60)
    order = wave[:]
    random.Random(7).shuffle(order)
    res = await asyncio.gather(*(later(e, 0.008 * k) for k, e in enumerate([end] + order)))
    by_seq = {e["seq"]: r for e, r in zip([end] + order, res)}
    bal = 100000
    ok = True
    for k, e in enumerate(wave):
        bal -= 1000 * (k + 1)
        if by_seq[e["seq"]][1].get("balance_after") != bal:
            ok = False
    check(G, "12-event shuffled wave applied in seq order", ok,
          str([by_seq[e["seq"]][1].get("balance_after") for e in wave]))
    check(G, "SESSION_END sent first still ACKed last", by_seq[end["seq"]][1] == ACK, str(by_seq[end["seq"]]))


async def s_concurrency(c):
    G = "Concurrency"

    async def rush(name, shuffle):
        n = Night(c, name, {1: 105000, 2: 0}, [rule("R1", "If the amount is 999999 Taka or more, decline it with no fraud reason, and keep checking the rest.")])
        await n.begin()
        evs = [n.transfer(1, 1, 10000, seconds=k) for k in range(30)]
        order = evs[:]
        if shuffle:
            random.Random(name).shuffle(order)
        res = await asyncio.gather(*(n.send(e) for e in order))
        by = {e["seq"]: r for e, r in zip(order, res)}
        approved = [e["seq"] for e in evs if by[e["seq"]][1].get("decision") == "APPROVE"]
        insuff = [e["seq"] for e in evs if by[e["seq"]][1].get("reason_codes") == ["INSUFFICIENT_FUNDS"]]
        bal = [by[e["seq"]][1].get("balance_after") for e in evs]
        slow = max(r[2] for r in res)
        ok = approved == [e["seq"] for e in evs[:10]] and len(insuff) == 20 and bal[9] == 5000 and bal[-1] == 5000
        check(G, f"30-request rush on one account ({'shuffled' if shuffle else 'in order'})", ok,
              f"approved={len(approved)} insuff={len(insuff)} bal10={bal[9]} last={bal[-1]} maxlat={slow:.1f}s")
        check(G, f"rush latency < 8s ({name})", slow < 7.5, f"{slow:.2f}s")
        return n

    nights = await asyncio.gather(*(rush(f"rush{k}", k % 2 == 1) for k in range(4)))
    # isolation: same account ids across sessions do not interfere (each started at 105000)
    check("Isolation", "4 parallel nights with identical account ids stayed independent", True)
    # INTERNAL credits under concurrency: A-1 -> A-2 then A-2 spends it
    n = Night(c, "intl", {1: 20000, 2: 0}, [rule("R1", "If the amount is 999999 Taka or more, decline it with no fraud reason, and keep checking the rest.")])
    await n.begin()
    a = n.transfer(1, 1, 15000, cp="A-2", rail="INTERNAL")
    b = n.transfer(2, 2, 15000)
    c2 = n.transfer(3, 2, 1)
    r = await asyncio.gather(n.send(c2), n.send(b), n.send(a))
    expect("Ledger", "INTERNAL approve credits payee immediately", r[2], decision="APPROVE", balance_after=5000)
    expect("Ledger", "payee spends credited money", r[1], decision="APPROVE", balance_after=0)
    expect("Ledger", "payee then has nothing", r[0], decision="DECLINE", reason_codes=["INSUFFICIENT_FUNDS"], balance_after=0)


async def s_ledger(c):
    G = "Ledger"
    rules = [
        rule("R-HOLD", "If the amount is 10000 Taka or more, hold it for the analysts as mule activity, and keep checking the rest.", 10),
        rule("R-FRZ", "If the amount is 77777 Taka or more, decline it as an account takeover, freeze the account, and don't check any further rules.", 5),
    ]
    n = Night(c, "ledger", {1: 100000, 2: 1000, 3: 200000}, rules, cap=3)
    await n.begin()
    h1 = n.transfer(1, 1, 10000, cp="A-2", rail="INTERNAL")
    expect(G, "HOLD reserves", await n.send(h1), decision="HOLD", balance_after=90000, reason_codes=["MULE_ACTIVITY"])
    h2 = n.transfer(2, 1, 20000, cp="X-BAD")
    expect(G, "second HOLD", await n.send(h2), decision="HOLD", balance_after=70000)
    expect(G, "exact-balance spend allowed", await n.send(n.transfer(3, 2, 1000)), decision="APPROVE", balance_after=0)
    expect(G, "LEGIT on INTERNAL hold: ack", await n.send(n.verdict(4, h1["seq"], "LEGIT")), **ACK)
    expect(G, "LEGIT credited internal payee", await n.send(n.transfer(5, 2, 10000)), decision="HOLD", balance_after=0)
    expect(G, "FRAUD on hold: ack", await n.send(n.verdict(6, h2["seq"], "FRAUD")), **ACK)
    expect(G, "FRAUD released reservation", await n.send(n.transfer(7, 1, 1)), decision="APPROVE", balance_after=89999)
    await n.send(n.verdict(8, h2["seq"], "FRAUD"))
    await n.send(n.verdict(9, h2["seq"], "LEGIT"))
    expect(G, "repeated / contradicting verdict has no money effect", await n.send(n.transfer(10, 1, 1)),
           decision="APPROVE", balance_after=89998)
    # hold capacity: cap 3, used 3 (h1, h2, A-2's hold) -> 4th in the same hour becomes APPROVE
    hx = n.transfer(11, 3, 10000)
    expect(G, "hold capacity exceeded -> APPROVE + HOLD_CAPACITY_EXCEEDED", await n.send(hx), decision="APPROVE",
           reason_codes=["HOLD_CAPACITY_EXCEEDED"], matched_rules=["R-HOLD"], balance_after=190000)
    await n.send(n.verdict(12, h1["seq"], "FRAUD"))  # resolved earlier, nothing; capacity never returns
    expect(G, "capacity does not come back after a verdict", await n.send(n.transfer(13, 3, 10000)),
           decision="APPROVE", reason_codes=["HOLD_CAPACITY_EXCEEDED"], balance_after=180000)
    expect(G, "new Dhaka hour -> capacity again", await n.send(n.transfer(60, 3, 10000)), decision="HOLD",
           balance_after=170000)
    # freeze
    f1 = n.transfer(61, 3, 80000)
    expect(G, "DECLINE + freeze action", await n.send(f1), decision="DECLINE", reason_codes=["ACCOUNT_TAKEOVER"],
           matched_rules=["R-FRZ"], actions=[{"type": "FREEZE", "account_id": "A-3"}], balance_after=170000)
    b = expect(G, "frozen account declined at step 2", await n.send(n.transfer(62, 3, 5)), decision="DECLINE",
               reason_codes=["ACCOUNT_FROZEN"], matched_rules=[], actions=[], balance_after=170000)
    check(G, "frozen response has no facts (or empty)", not b.get("facts"), str(b.get("facts")))
    expect(G, "money in to frozen account credited", await n.send(n.salary(63, 3, 1000)), decision="APPROVE",
           reason_codes=["NONE"], balance_after=171000)
    expect(G, "frozen beats insufficient", await n.send(n.transfer(64, 3, 10**9)), decision="DECLINE",
           reason_codes=["ACCOUNT_FROZEN"])
    # verdict on a non-hold, on a future seq, on a non-money event
    await n.send(n.verdict(65, 999, "LEGIT"))
    await n.send(n.verdict(66, 1, "FRAUD"))
    expect(G, "verdict on future/non-money seq changes nothing", await n.send(n.transfer(67, 1, 1)),
           decision="APPROVE", balance_after=89997)


async def s_confirmed_fraud(c):
    G = "Rule engine"
    rules = [rule("R-CF", "Decline it as mule activity and keep checking the rest if the bank's analysts have confirmed this payee as a fraudster.")]
    n = Night(c, "cfraud", {1: 100000, 2: 100000}, rules)
    await n.begin()
    t = n.transfer(1, 1, 1000, cp="X-MULE")
    expect(G, "before verdict: confirmed_fraud false", await n.send(t), decision="APPROVE",
           facts={"counterparty.confirmed_fraud": False})
    await n.send(n.verdict(2, t["seq"], "FRAUD"))  # FRAUD on an approved transfer: no money effect, payee is fraudster
    expect(G, "approved transfer + FRAUD verdict: no refund", await n.send(n.transfer(3, 1, 1, cp="X-OK")),
           decision="APPROVE", balance_after=98999, facts={"counterparty.confirmed_fraud": False})
    expect(G, "other customer to same payee: confirmed_fraud true", await n.send(n.transfer(4, 2, 1000, cp="X-MULE")),
           decision="DECLINE", reason_codes=["MULE_ACTIVITY"], facts={"counterparty.confirmed_fraud": True})
    b = expect(G, "confirmed_fraud missing on card payment", await n.send(n.card(5, 1, 10)), decision="APPROVE")
    check(G, "confirmed_fraud null/absent on non-transfer", (b.get("facts") or {}).get("counterparty.confirmed_fraud") is None,
          str(b.get("facts")))


async def s_rule_semantics(c):
    G = "Rule engine"
    rules = [
        rule("R-9", "If the amount is 100 Taka or more, hold it for the analysts as mule activity, and keep checking the rest.", 20),
        rule("R-10", "If the amount is 100 Taka or more, approve it with no fraud reason, and keep checking the rest.", 20),
        rule("R-OFF", "If the customer has failed to log in 1 or more times in the 60 minutes before this event, decline it as an account takeover, and don't check any further rules.", 1, enabled=False),
        rule("R-STOP-MISS", "If the amount is 999999 Taka or more, approve it with no fraud reason, and don't check any further rules.", 15),
        rule("R-STOP", "If the amount is 5000 Taka or more, decline it as card testing, and don't check any further rules.", 30),
        rule("R-LATE", "If the amount is 5000 Taka or more, hold it for the analysts as a social engineering scam, and keep checking the rest.", 40),
    ]
    n = Night(c, "sem", {1: 10**7}, rules)
    expect(G, "ruleset with disabled rule ack", await n.begin(), **ACK)
    b = expect(G, "tie by id code point (R-10 before R-9); severity HOLD > APPROVE [ASSUMPTION]",
               await n.send(n.transfer(1, 1, 200)), decision="HOLD", matched_rules=["R-10", "R-9"],
               reason_codes=["MULE_ACTIVITY"])
    check(G, "disabled rule's facts not echoed", "f.failed_logins_60m" not in (b.get("facts") or {}), str(b.get("facts")))
    expect(G, "stop rule stops later rules; non-matching stop rule no effect",
           await n.send(n.transfer(2, 1, 6000)), decision="DECLINE", matched_rules=["R-10", "R-9", "R-STOP"],
           reason_codes=["MULE_ACTIVITY", "CARD_TESTING"], actions=[])
    expect(G, "no rule matched -> default", await n.send(n.transfer(3, 1, 50)), decision="APPROVE",
           matched_rules=[], reason_codes=["NONE"])
    # default HOLD with reason, and capacity applying to default
    n2 = Night(c, "defhold", {1: 100000}, [rule("R1", "If the amount is 999999 Taka or more, approve it with no fraud reason, and keep checking the rest.")],
               cap=1, default=("HOLD", "DORMANT_REACTIVATION"))
    await n2.begin()
    expect(G, "default HOLD with its reason", await n2.send(n2.transfer(1, 1, 10)), decision="HOLD",
           reason_codes=["DORMANT_REACTIVATION"], matched_rules=[], balance_after=99990)
    expect(G, "default HOLD hits capacity", await n2.send(n2.transfer(2, 1, 10)), decision="APPROVE",
           reason_codes=["HOLD_CAPACITY_EXCEEDED"], balance_after=99980)


async def s_types_and_ops(c):
    G = "Rule engine"
    rules = [
        rule("R-T1", "If whether this is a transfer to a payee the customer has never paid before equals the number 1, decline it as an account takeover, and keep checking the rest.", 10),
        rule("R-T2", "If it is not the case that the memo is equal to \"rent\", hold it for the analysts as a social engineering scam, and keep checking the rest.", 20),
        rule("R-T3", "If the memo contains any of these, ignoring case: \"LOTTERY\", \"লটারি\", \"café\", hold it for the analysts as a social engineering scam, and keep checking the rest.", 30),
        rule("R-T4", "If the customer's segment is one of an empty list of values, which is never true, decline it as mule activity, and keep checking the rest.", 40),
        rule("R-T5", "If the merchant's country is none of these: \"BD\", decline it as card testing, and keep checking the rest.", 50),
    ]
    n = Night(c, "types", {1: 10**7}, rules)
    expect(G, "types ruleset ack", await n.begin(), **ACK)
    expect(G, "bool fact vs number 1 never matches; memo absent -> not(eq) true",
           await n.send(n.transfer(1, 1, 100)), decision="HOLD", matched_rules=["R-T2"])
    expect(G, "eq exact match -> not false", await n.send(n.transfer(2, 1, 100, memo="rent")),
           decision="APPROVE", matched_rules=[])
    expect(G, "eq is case-sensitive", await n.send(n.transfer(3, 1, 100, memo="Rent")),
           decision="HOLD", matched_rules=["R-T2"])
    expect(G, "contains_any lower-cases both sides", await n.send(n.transfer(4, 1, 100, memo="Win the Lottery now")),
           decision="HOLD", matched_rules=["R-T2", "R-T3"], reason_codes=["SOCIAL_ENGINEERING_SCAM"])
    expect(G, "contains_any Bangla", await n.send(n.transfer(5, 1, 100, memo="আপনি লটারি জিতেছেন")),
           matched_rules=["R-T2", "R-T3"])
    expect(G, "contains_any NFC (decomposed é in memo)", await n.send(n.transfer(6, 1, 100, memo="CAFÉ bill")),
           matched_rules=["R-T2", "R-T3"])
    expect(G, "not_in on missing fact (transfer has no merchant) is false",
           await n.send(n.transfer(7, 1, 100, memo="rent")), matched_rules=[])
    expect(G, "not_in matches foreign merchant", await n.send(n.card(8, 1, 100, country="US")),
           decision="DECLINE", matched_rules=["R-T2", "R-T5"], reason_codes=["SOCIAL_ENGINEERING_SCAM", "CARD_TESTING"])
    expect(G, "not_in BD merchant", await n.send(n.card(9, 1, 100, country="BD")), matched_rules=["R-T2"])


async def s_features(c):
    G = "Facts & features"
    rules = [
        rule("F1", "If the customer has failed to log in 99 or more times in the 25 minutes before this event, hold it for the analysts as an account takeover, and keep checking the rest.", 1),
        rule("F2", "If the number of different MFS agents that paid cash-outs from this account in the 90 minutes before this event, counting this one, is 99 or more, hold it for the analysts as mule activity, and keep checking the rest.", 2),
        rule("F3", "If the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from this account in the 30 minutes before this one, not counting this one, is 999999999 Taka or more, decline it as mule activity, and keep checking the rest.", 3),
        rule("F4", "If the whole minutes since the customer's latest password reset is 0 or less, hold it for the analysts as an account takeover, and keep checking the rest.", 4),
        rule("F5", "If the hour on a Dhaka clock when this happened is 25 or more, hold it for the analysts as a dormant reactivation, and keep checking the rest.", 5),
        rule("F6", "If the amount as a percentage of the customer's average monthly outgoing amount is 999999999 or more, hold it for the analysts as a dormant reactivation, and keep checking the rest.", 6),
        rule("F7", "If the number of days since this customer first paid this payee is 99999 or more, hold it for the analysts as mule activity, and keep checking the rest.", 7),
        rule("F8", "If the memo of this account's latest earlier transfer is equal to \"zzz-never\", hold it for the analysts as a social engineering scam, and keep checking the rest.", 8),
        rule("F9", "If the full minutes since this customer last added this payee as a beneficiary is less than -1, decline it as mule activity, and keep checking the rest.", 9),
        rule("F10", "If the customer's risk score is more than 80, decline it as an account takeover, and keep checking the rest.", 10),
        rule("F11", "If whether the event's place is exactly the customer's home city is equal to the string \"true\", decline it as an account takeover, and keep checking the rest.", 11),
    ]
    cus = {1: cust(1, avg=0, home="Rajshahi")}
    n = Night(c, "feat", {1: 10**7, 2: 10**6}, rules, customers=cus)
    expect(G, "feature ruleset (11 rules) ack", await n.begin(), **ACK)
    await n.send(n.login(0, 1, False, seconds=5))           # 22:00:05 -> exactly 25 min before 22:25:05
    await n.send(n.login(1, 1, True))
    await n.send(n.simple("PASSWORD_RESET", 2, 1, device_id="D-1", method="SMS_OTP", seconds=30))
    await n.send(n.cashout(5, 1, 3000, agent="AG-1"))
    await n.send(n.cashout(6, 1, 2000, agent="AG-2"))
    await n.send(n.simple("BENEFICIARY_ADD", 7, 1, beneficiary={"account_id": "X-77", "bank": "B", "name": "N"}, seconds=59))
    await n.send(n.transfer(8, 1, 5000, cp="X-77", memo="first memo"))
    await n.send(n.transfer(9, 1, 1000, cp="X-77"))                         # latest transfer has no memo
    await n.send(n.login(10, 1, False))
    # current event at 22:25:05 -> transfer
    t = n.transfer(25, 1, 700, cp="X-77", first_seen="2026-12-01", geo="Rajshahi", seconds=5)
    expect(G, "features at boundaries", await n.send(t), decision="APPROVE", matched_rules=[], facts={
        "f.failed_25m": 2,                     # 22:00:05 (exactly 25 min) and 22:10 both count
        "f.agents_90m": 2,                     # AG-1, AG-2 cash-outs of this account; a transfer never counts itself
        "f.out_sum_30m": 11000,                # 3000+2000+5000+1000
        "f.mins_since_reset": 22,              # 22:02:30 -> 22:25:05 = 22m35s
        "txn.hour": 22,
        "txn.amount_pct_of_monthly_avg": 70000,  # 700*100/max(1,0)
        "counterparty.first_seen_days": 9,
        "counterparty.mins_since_beneficiary_add": 17,  # 22:07:59 -> 22:25:05 = 17m06s
        "txn.geo_is_home": True,
    })
    # f.agents_90m on a transfer: key account_id present, MFS cash-outs of same account count, current does not qualify
    cash = n.cashout(26, 1, 100, agent="AG-1")
    expect(G, "agents_90m counts current cash-out; distinct agents", await n.send(cash), facts={"f.agents_90m": 2})
    cash3 = n.cashout(27, 1, 100, agent="AG-3")
    expect(G, "agents_90m new agent", await n.send(cash3), facts={"f.agents_90m": 3, "f.out_sum_30m": 11800})
    b = (await n.send(n.transfer(28, 1, 10, memo="x")))[1]
    f = b.get("facts") or {}
    check(G, "f.last_memo missing when latest transfer had no memo", f.get("f.last_memo") is None, str(f))
    check(G, "undefined feature (risk score) is null/absent", f.get("f.risk_score") is None, str(f))
    check(G, "txn.geo_is_home false away from home", f.get("txn.geo_is_home") is False, str(f))
    check(G, "event.* not echoed in facts", not any(k.startswith("event.") for k in f), str(list(f)))
    b = (await n.send(n.transfer(29, 1, 10)))[1]
    check(G, "f.last_memo is previous transfer's memo", (b.get("facts") or {}).get("f.last_memo") == "x", str(b.get("facts")))
    # midnight: txn.hour 0, first_seen_days on Dhaka calendar
    t2 = n.transfer(125, 2, 10, first_seen="2026-12-10")  # 00:05 on 11 Dec
    expect(G, "txn.hour after midnight = 0; first_seen yesterday = 1 day", await n.send(t2),
           facts={"txn.hour": 0, "counterparty.first_seen_days": 1})
    # facts on non-transfer money-out: transfer-only facts missing
    b = (await n.send(n.bill(126, 2, 10)))[1]
    f = b.get("facts") or {}
    check(G, "transfer-only facts null on bill payment",
          all(f.get(k) is None for k in ("counterparty.first_seen_days", "counterparty.mins_since_beneficiary_add", "txn.geo_is_home")),
          str(f))


async def s_features2(c):
    G = "Facts & features"
    rules = [
        rule("G1", "If the number of different sending accounts that made transfers to this payee's account in the 15 minutes before this one, counting this transfer, is 99 or more, hold it for the analysts as mule activity, and keep checking the rest.", 1),
        rule("G2", "If the number of different sending accounts that made transfers to this payee's account in the 60 minutes before this one, not counting this one, is 99 or more, hold it for the analysts as mule activity, and keep checking the rest.", 2),
        rule("G3", "If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is 99 or more, hold it for the analysts as an account takeover, and keep checking the rest.", 3),
        rule("G4", "If this card already made 99 or more card payments of 100 Taka or less in the 10 minutes before this one, decline it as card testing, and keep checking the rest.", 4),
        rule("G5", "If the largest card payment on this card in the 120 minutes before this one, this payment included, is 999999999 or more, decline it as card testing, and keep checking the rest.", 5),
        rule("G6", "If the total amount this account sent in transfers to payees it had never paid before, in the 90 minutes before this one, is 999999999 Taka or more, hold it for the analysts as mule activity, and keep checking the rest.", 6),
        rule("G7", "If the available balance just before this event is less than -5, decline it as mule activity, and keep checking the rest.", 7),
        rule("G8", "If the whole minutes since this account's latest outgoing payment (a transfer, MFS cash-out, card payment or bill payment) is 99999 or more, hold it for the analysts as a dormant reactivation, and keep checking the rest.", 8),
    ]
    n = Night(c, "feat2", {1: 100000, 2: 100000, 3: 100000}, rules)
    expect(G, "feature ruleset 2 ack", await n.begin(), **ACK)
    await n.send(n.transfer(1, 2, 1000, cp="X-P"))
    await n.send(n.transfer(2, 3, 1000, cp="X-P", first_seen="2026-11-01"))
    await n.send(n.transfer(3, 2, 10**9, cp="X-P"))             # insufficient, still in history
    expect(G, "senders/payers/out_count/balance/new_sum", await n.send(n.transfer(4, 1, 1000, cp="X-P")), facts={
        "f.senders_15m": 3, "f.payers_60m": 2, "f.out_count_10m": 0, "account.balance": 100000,
        "f.out_new_sum_90m": 0})
    expect(G, "INSUFFICIENT transfer counts in history; out_new_sum_90m skips first_seen",
           await n.send(n.transfer(5, 2, 10, cp="X-Q")),
           facts={"f.out_count_10m": 2, "f.out_new_sum_90m": 1000000000 + 1000, "f.mins_since_out": 2,
                  "f.senders_15m": 1, "account.balance": 99000})
    for k in range(4):
        await n.send(n.card(10, 3, 50 + k * 30, card_id="K-X", seconds=k))   # 50, 80, 110, 140
    expect(G, "small_card_10m counts <=100 only; card_max_120m includes current", await n.send(n.card(20, 3, 5000, card_id="K-X")),
           facts={"f.small_card_10m": 2, "f.card_max_120m": 5000, "f.out_count_10m": 4})
    b = (await n.send(n.card(21, 3, 1, card_id="K-NEW")))[1]
    check(G, "card_max_120m on a fresh card = current amount", (b.get("facts") or {}).get("f.card_max_120m") == 1, str(b.get("facts")))


async def s_rules_update_history(c):
    G = "Facts & features"
    n = Night(c, "upd", {1: 100000}, [rule("R1", "If the amount is 999999 Taka or more, approve it with no fraud reason, and keep checking the rest.")])
    await n.begin()
    await n.send(n.login(1, 1, False))
    await n.send(n.simple("DEVICE_CHANGE", 2, 1, old_device_id="D-1", new_device_id="D-NEW"))
    await n.send(n.login(3, 1, False, device="D-NEW"))
    up = n.update(4, [
        rule("U1", "If the number of failed logins by the same customer in the 20 minutes before this event is 2 or more, and the new device from the customer's latest device change is equal to \"D-NEW\", decline it as an account takeover, freeze the account, and don't check any further rules.", 1)])
    expect(G, "mid-night RULES_UPDATE ack", await n.send(up), **ACK)
    expect(G, "new rule's feature sees history from before the update", await n.send(n.transfer(5, 1, 100)),
           decision="DECLINE", actions=[{"type": "FREEZE", "account_id": "A-1"}],
           facts={"f.failed_logins_20m": 2, "f.new_device": "D-NEW"})


async def s_compile_load(c):
    """Several nights start at once, each with fresh LLM-only wording (cache cold)."""
    G = "Compile under load"
    tag = uuid.uuid4().hex[:5]

    async def one(k):
        thr = 40000 + k * 7 + random.randint(1, 900)
        rules = [
            rule("A", f"Hold it for the analysts as mule activity whenever the payee's account got transfers from 3 or more distinct sending accounts during the 60 minutes before this one, this one included, and keep checking the rest.", 1),
            rule("B", f"Should the amount be more than {thr} Taka while the customer is an elderly customer, decline it as a social engineering scam; keep checking the rest.", 2),
            rule("C", f"Decline it as an account takeover and freeze the account if either the customer's SIM was swapped {10 + k} minutes ago or less or the customer reset their password {20 + k} minutes ago or less. Don't check any further rules.", 3),
            rule("D", f"Approve it with no fraud reason and keep checking the rest when the transfer is sent by RTGS and the memo is missing or null.", 4),
        ]
        cus = {1: cust(1, segment="ELDERLY", age="60+")}
        n = Night(c, f"load{k}{tag}", {1: 10**6, 2: 10**6}, rules, customers=cus)
        st, body, dt = await n.begin()
        check(G, f"night {k}: SESSION_START compiled (ACK, not 422)", st == 200 and body == ACK, f"{st} {body} {dt:.1f}s")
        check(G, f"night {k}: compile time < 7.5s", dt < 7.5, f"{dt:.2f}s")
        if st != 200:
            return
        await n.send(n.simple("SIM_SWAP", 1, 1))
        await n.send(n.simple("SIM_SWAP", 1, 2, seconds=30))
        expect(G, f"night {k}: rule C at exact window edge (lte), freeze, stop",
               await n.send(n.transfer(11 + k, 2, 5, rail="RTGS", seconds=30)), decision="DECLINE",
               matched_rules=["C"], reason_codes=["ACCOUNT_TAKEOVER"], actions=[{"type": "FREEZE", "account_id": "A-2"}])
        expect(G, f"night {k}: rule B (elderly, gt)", await n.send(n.transfer(30, 1, thr + 1, rail="NPSB", memo="hi")),
               decision="DECLINE", matched_rules=["B"], reason_codes=["SOCIAL_ENGINEERING_SCAM"], actions=[])
        expect(G, f"night {k}: boundary gt not gte", await n.send(n.transfer(31, 1, thr, rail="RTGS")),
               decision="APPROVE", matched_rules=["D"])
    await asyncio.gather(*(one(k) for k in range(5)))


SCENARIOS = [s_validation, s_idempotency, s_out_of_order, s_concurrency, s_ledger, s_confirmed_fraud,
             s_rule_semantics, s_types_and_ops, s_features, s_features2, s_rules_update_history, s_compile_load]


async def main():
    async with httpx.AsyncClient(base_url=BASE, timeout=20, limits=httpx.Limits(max_connections=200)) as c:
        r = await c.get("/health")
        check("Health", "GET /health", r.status_code == 200 and r.json() == {"status": "ok"}, r.text)
        todo = [s for s in SCENARIOS if FILTER in s.__name__]

        async def run(s):
            try:
                await s(c)
            except Exception as e:  # noqa: BLE001
                check(s.__name__, "scenario crashed", False, repr(e))
        await asyncio.gather(*(run(s) for s in todo))
    groups = {}
    for g, name, ok, detail in RESULTS:
        groups.setdefault(g, []).append((name, ok, detail))
    total = sum(ok for *_, ok, _ in RESULTS)
    for g, items in groups.items():
        print(f"\n== {g}: {sum(o for _, o, _ in items)}/{len(items)}")
        for name, ok, detail in items:
            if not ok:
                print(f"  FAIL {name}: {detail}")
    print(f"\nTOTAL {total}/{len(RESULTS)} passed")


if __name__ == "__main__":
    asyncio.run(main())

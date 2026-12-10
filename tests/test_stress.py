"""Reproducible generated nights with an independent ledger oracle."""
import asyncio
import copy
import json
import random

import httpx
import pytest

from nw.app import app
from nw import compiler, engine
from nw.gemini import KeyPool
from nw.local_rules import parse
from nw.rules import evaluate
from test_engine import START, bill, ev
from test_more import tr


@pytest.mark.parametrize("seed", range(100))
async def test_scrambled_ledger(seed):
    rng = random.Random(seed)
    start = copy.deepcopy(START)
    sid = f"stress-{seed}"
    start["session_id"] = sid
    config = start["config"]
    config["rules"]["rules"] = []
    config["accounts"].append({"account_id": "A-2", "customer_id": "C-2", "balance": 1000})
    accounts = ["A-1", "A-2"]
    balances = [2000, 1000]
    events, expected = [], {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/decide", json=start)).json()["decision"] == "ACK"
        for seq in range(2, 32):
            src = rng.randrange(2)
            amount = rng.choice([1, 2**40, max(1, balances[src]), balances[src] + 1, rng.randint(1, 1000)])
            event = tr(seq, amount, accounts[1-src])
            is_credit = rng.randrange(4) == 0
            if is_credit:
                event = ev(seq, "SALARY_CREDIT", amount=amount, customer=event["customer"], source="salary")
            event.update(session_id=sid, account_id=accounts[src])
            event["customer"] = dict(event["customer"], id=f"C-{1+src}")
            decision = "APPROVE"
            if is_credit:
                balances[src] += amount
            elif balances[src] >= amount:
                balances[src] -= amount
                balances[1-src] += amount
            else:
                decision = "DECLINE"
            expected[seq] = decision, balances[src]
            events.append(event)
        events += rng.sample(events, 5)
        rng.shuffle(events)
        replies = await asyncio.gather(*(client.post("/decide", json=e) for e in events))
        for event, reply in zip(events, replies):
            assert reply.status_code == 200
            body = reply.json()
            assert (body["decision"], body["balance_after"]) == expected[event["seq"]]


@pytest.mark.parametrize("seed", range(100))
def test_generated_amount_rules(seed):
    n = random.Random(seed).randrange(1, 2**48)
    for prefix, cmp in [("at least", int.__ge__), ("no more than", int.__le__),
                        ("more than", int.__gt__), ("less than", int.__lt__)]:
        rule = parse(f"If the amount is {prefix} {n} Taka, hold it as mule activity, and keep checking the rest.")
        for delta in (-1, 0, 1):
            assert evaluate(rule["when"], lambda key: n + delta if key == "event.amount" else None) == cmp(n+delta, n)
        assert rule["then"]["decision"] == "HOLD" and not rule["stop"]


async def test_inflight_duplicate_and_failed_update(monkeypatch):
    start = copy.deepcopy(START)
    start["session_id"] = "edge"
    rules = start["config"]["rules"]
    rules["rules"][0]["text"] = "working"
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def compile_text(text):
        if text == "broken":
            entered.set()
            await gate.wait()
            raise compiler.CompileError("simulated")
        return {"when": {"all": []}, "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"}, "stop": True}
    monkeypatch.setattr(compiler, "compile_text", compile_text)
    compiler._cache.clear()
    async def send(event):
        return await engine.handle(json.dumps(dict(event, session_id="edge")).encode())
    assert (await send(start))[0] == 200
    update = ev(2, "RULES_UPDATE", rules=copy.deepcopy(rules))
    update["rules"]["rules"].append(dict(rules["rules"][0], id="B", text="broken"))
    first = asyncio.create_task(send(update))
    await asyncio.wait_for(entered.wait(), 1)
    duplicate = asyncio.create_task(send(update))
    await asyncio.sleep(0)
    gate.set()
    ack = (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    assert await first == await duplicate == ack     # B is left out (and retried); A works
    assert (await send(bill(3, 120)))[1]["decision"] == "HOLD"
    for task in list(engine._BACKGROUND):
        task.cancel()


async def test_reported_predebit_balance():
    start = copy.deepcopy(START)
    start["session_id"] = "snapshot"
    start["config"]["rules"]["rules"] = []
    async def send(event):
        return await engine.handle(json.dumps(dict(event, session_id="snapshot")).encode())
    await send(start)
    session = engine.SESSIONS["snapshot"]
    session.rules = [compiler.check_compiled("first", {"when": {"all": []}, "then": {"decision": "APPROVE", "reason": "NONE"}, "stop": True}),
                     compiler.check_compiled("later", {"when": {"fact": "account.balance", "op": "gt", "value": 0}, "then": {"decision": "HOLD", "reason": "NONE"}, "stop": True})]
    _, body = await send(bill(2, 100))
    assert (body["balance_after"], body["facts"]["account.balance"]) == (1900, 2000)


async def test_key_pool():
    pool = KeyPool("a,b,b", .02)
    assert await pool.acquire() == "a"
    assert await pool.acquire() == "b"
    loop = asyncio.get_running_loop()
    t = loop.time()
    assert await pool.acquire() == "a"
    assert loop.time() - t >= .019
    pool.throttle("a", "60")
    assert await pool.acquire() == "b"          # only the rate-limited key cools down
    pool.throttle("b", "60")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(pool.acquire(), .02)


async def test_multiple_missing_slots():
    start = copy.deepcopy(START)
    start["config"]["rules"]["rules"] = []
    start["config"]["gap_timeout_ms"] = 50
    async def send(event):
        return await engine.handle(json.dumps(dict(event, session_id="holes")).encode())
    await send(start)
    clock = asyncio.get_running_loop().time
    t = clock()
    replies = await asyncio.gather(*(send(bill(seq, 1)) for seq in range(3, 32, 2)))
    assert [body["balance_after"] for _, body in replies] == list(range(1999, 1984, -1))
    assert .04 <= clock() - t < .65
    assert await send(bill(2, 1)) == (409, {"error": "STALE_SEQ"})


@pytest.mark.parametrize("window", [15, 30, 60, 90])
def test_window_boundaries(window):
    from nw.features import Hist, resolve_fact
    event = bill(5, 2)
    for offset in range(-30, 31):
        history = [Hist(bill(2, 7), 10000 - window * 60 + offset)]
        assert resolve_fact(f"f.out_sum_{window}m", event, 10000, history, None) == (7 if offset >= 0 else 0)


async def test_concurrent_sessions_with_live_rules():
    async def run_session(index):
        sid = f"active-{index}"
        start = copy.deepcopy(START)
        cfg = start["config"]
        cfg["accounts"][0]["balance"] = 6000
        cfg["rules"]["rules"][0]["text"] = "If the amount is at least 100 Taka, hold it as mule activity, and keep checking the rest."
        cfg["hold_capacity_per_hour"] = 3 + index
        async def send(event):
            return await engine.handle(json.dumps(dict(event, session_id=sid)).encode())
        assert (await send(start))[0] == 200
        results = await asyncio.gather(*(send(bill(i, 100)) for i in range(31, 1, -1)))
        for seq, (status, body) in zip(range(31, 1, -1), results):
            assert status == 200
            assert body["balance_after"] == 6000 - 100 * (seq-1)
            assert body["decision"] == ("HOLD" if seq-1 <= 3+index else "APPROVE")
            assert body["matched_rules"] == ["R1"]
    await asyncio.gather(*(run_session(i) for i in range(12)))


@pytest.mark.parametrize("seed", range(40))
async def test_invalid_events_do_not_consume_seq(seed):
    rng = random.Random(seed)
    sid = f"invalid-{seed}"
    async def send(event):
        return await engine.handle(json.dumps(dict(event, session_id=sid)).encode())
    start = copy.deepcopy(START)
    start["config"]["rules"]["rules"] = []
    await send(start)
    valid = tr(2, rng.randint(1, 999), to="X-1", rail="NPSB")
    for key in ("amount", "rail", "customer", "account_id", "counterparty", "ts", "received_at", "device_id", "geo"):
        for absent in (True, False):
            bad = valid.copy()
            if absent:
                del bad[key]
            else:
                bad[key] = None
            assert await send(bad) == (400, {"error": "MISSING_FIELD"})
    for amount in (False, True, 0, -1, "20", 1.5):
        assert await send(dict(valid, amount=amount)) == (400, {"error": "INVALID_FIELD"})
    for bad in (dict(valid, rail="INTERNAL"), dict(valid, account_id="unknown")):
        assert await send(bad) == (400, {"error": "UNKNOWN_ACCOUNT"})
    status, body = await send(valid)
    assert status == 200 and body["balance_after"] == 2000 - valid["amount"]
    assert await send(valid) == (status, body)
    assert await send(dict(valid, amount=valid["amount"]+1)) == (409, {"error": "PAYLOAD_MISMATCH"})


@pytest.mark.parametrize("n", [-2**63, -1, 0, 1, 2**31, 2**63, 2**120])
def test_strict_types_and_unicode(n):
    from nw.rules import leaf
    for value in (True, False, str(n), None):
        for op in ("eq", "neq", "gt", "gte", "lt", "lte"):
            assert not leaf(n, op, value)
    for fact in (None, True, n):
        assert not leaf(fact, "contains_any", [""])
    assert not leaf(None, "not_in", [])
    assert leaf("CAFE\u0301 উপহার", "contains_any", ["café"])
    assert leaf("CAFE\u0301 উপহার", "contains_any", ["উপহার"])
    assert not leaf("উপহার", "contains_any", [])
    assert evaluate({"not": {"any": []}}, lambda _: None)


@pytest.mark.parametrize("rail", ["NPSB", "RTGS", "BEFTN", "INTERNAL"])
@pytest.mark.parametrize("segment", ["SALARIED", "STUDENT", "ELDERLY", "GENERAL", "BUSINESS", "EXPAT_FAMILY"])
def test_local_rail_segments(rail, segment):
    text = (f"If the transfer is sent by {rail} and the customer is {segment.lower().replace('_', ' ')}, "
            "decline it as mule activity, freeze the account, and don't check any further rules.")
    rule = parse(text)
    assert rule["when"] == {"all": [{"fact": "event.rail", "op": "eq", "value": rail},
                                     {"fact": "event.customer.segment", "op": "eq", "value": segment}]}
    assert rule["then"]["freeze"] and rule["stop"]

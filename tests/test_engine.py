import asyncio, copy, time

import httpx
import pytest

from nw import compiler, engine
from nw.app import app

CUST = {"id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 10,
        "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka"}
RULE = {"when": {"fact": "event.amount", "op": "gte", "value": 500},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}


def ev(seq, typ, **kw):
    return {"session_id": "S", "seq": seq, "type": typ, "ts": f"2026-12-10T22:{seq:02d}:00+06:00",
            "received_at": f"2026-12-10T22:{seq:02d}:01+06:00", **kw}


def bill(seq, amount):
    return ev(seq, "BILL_PAY", customer=CUST, account_id="A-1", amount=amount, biller_category="GAS")


START = ev(1, "SESSION_START", config={
    "night_start": "2026-12-10T22:00:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
    "hold_capacity_per_hour": 1, "gap_timeout_ms": 300,
    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 2000}],
    "rules": {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"},
              "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": "big"}]}})


@pytest.fixture
async def c(monkeypatch):
    async def fake(text):
        return copy.deepcopy(RULE)
    monkeypatch.setattr(compiler, "compile_text", fake)
    compiler._cache.clear(); engine.SESSIONS.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as cl:
        r = await cl.post("/decide", json=START)
        assert r.status_code == 200
        yield cl


async def post(c, e):
    r = await c.post("/decide", json=e)
    return r.status_code, r.json()


async def test_hold_capacity_balance_and_verdict(c):
    s, b = await post(c, bill(2, 600))
    assert (b["decision"], b["balance_after"], b["facts"]) == ("HOLD", 1400, {})
    s, b = await post(c, bill(3, 700))          # capacity 1/hour used up
    assert (b["decision"], b["reason_codes"], b["matched_rules"], b["balance_after"]) == (
        "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R1"], 700)
    await post(c, ev(4, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))
    s, b = await post(c, bill(5, 100))
    assert b["balance_after"] == 1200           # 700 + 600 released - 100


async def test_funds_and_duplicates(c):
    s, b = await post(c, bill(2, 5000))
    assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert await post(c, bill(2, 5000)) == (s, b)
    assert (await post(c, bill(2, 4000)))[1] == {"error": "PAYLOAD_MISMATCH"}


async def test_gap_timeout_and_stale(c):
    t0 = time.monotonic()
    s, b = await post(c, bill(3, 10))           # seq 2 never arrives
    assert 0.25 < time.monotonic() - t0 < 1.5 and s == 200
    assert await post(c, bill(2, 10)) == (409, {"error": "STALE_SEQ"})


async def test_out_of_order_wave(c):
    async def late():
        await asyncio.sleep(0.05)
        return await post(c, bill(2, 10))
    r3, r2 = await asyncio.gather(post(c, bill(3, 10)), late())   # 3 waits; 2 releases both
    assert r2[1]["balance_after"] == 1990 and r3[1]["balance_after"] == 1980


async def test_validation(c):
    assert (await post(c, {**bill(2, 10), "amount": -1}))[1] == {"error": "INVALID_FIELD"}
    assert (await post(c, {**bill(2, 10), "session_id": "nope"}))[1] == {"error": "UNKNOWN_SESSION"}
    assert (await post(c, {**bill(2, 10), "account_id": "A-9"}))[1] == {"error": "UNKNOWN_ACCOUNT"}
    assert (await post(c, {**bill(2, 10), "type": "X"}))[1] == {"error": "UNKNOWN_TYPE"}
    bad = bill(2, 10); del bad["biller_category"]
    assert (await post(c, bad))[1] == {"error": "MISSING_FIELD"}
    r = await c.post("/decide", content=b"{nope")
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
    assert (await post(c, bill(2, 10)))[0] == 200   # invalid events did not take seq 2's turn

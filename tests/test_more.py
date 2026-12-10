import copy, json

import httpx
import pytest

from nw import compiler, engine
from nw.app import app
from nw.compiler import CompileError
from nw.features import Hist, resolve_fact
from nw.validation import parse_ts
from test_engine import CUST, START, ev, post

N0 = ("If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was "
      "swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.")
GOOD = {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                         {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"}, "stop": False}


async def test_feedback_loop_fixes_wrong_number(monkeypatch):
    monkeypatch.setattr(compiler, "parse_local_rule", lambda _: None)
    wrong = copy.deepcopy(GOOD); wrong["when"]["all"][1]["value"] = 70
    calls = []
    async def chat(model, messages, budget):
        calls.append(messages)
        return json.dumps(wrong if len(calls) == 1 else GOOD)
    monkeypatch.setattr(compiler, "_chat", chat)
    monkeypatch.setattr(compiler, "FAST_MODEL", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    out = await compiler.compile_text(N0)
    assert out["when"] == GOOD["when"] and len(calls) == 2
    assert "70" in calls[1][-1]["content"]


async def test_outcome_words_override_model(monkeypatch):
    monkeypatch.setattr(compiler, "parse_local_rule", lambda _: None)
    bad = copy.deepcopy(GOOD); bad["then"] = {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}
    bad["stop"] = True
    async def chat(model, messages, budget):
        return json.dumps(bad)
    monkeypatch.setattr(compiler, "_chat", chat)
    monkeypatch.setattr(compiler, "FAST_MODEL", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    out = await compiler.compile_text(N0)
    assert out["then"] == {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False} and out["stop"] is False


RULES = {
    "freeze": {"when": {"fact": "event.amount", "op": "gte", "value": 900},
               "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}, "stop": True},
    "hold": {"when": {"fact": "event.rail", "op": "eq", "value": "INTERNAL"},
             "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False},
}


@pytest.fixture
async def c2(monkeypatch):
    async def fake(text):
        if text == "broken":
            raise CompileError("nope")
        return copy.deepcopy(RULES[text])
    monkeypatch.setattr(compiler, "compile_text", fake)
    compiler._cache.clear(); engine.SESSIONS.clear()
    start = copy.deepcopy(START)
    start["config"]["hold_capacity_per_hour"] = 5
    start["config"]["accounts"].append({"account_id": "A-2", "customer_id": "C-2", "balance": 0})
    start["config"]["rules"]["rules"] = [
        {"id": "R-F", "priority": 2, "enabled": True, "text": "freeze"},
        {"id": "R-H", "priority": 3, "enabled": True, "text": "hold"},
        {"id": "R-X", "priority": 0, "enabled": False, "text": "broken"}]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as cl:
        r = await cl.post("/decide", json=start)
        assert (r.status_code, r.json()["decision"]) == (200, "ACK")
        yield cl


def tr(seq, amount, to="A-2", rail="INTERNAL"):
    return ev(seq, "TRANSFER", customer=CUST, account_id="A-1", amount=amount, rail=rail, device_id="D1", geo="Dhaka",
              counterparty={"account_id": to, "bank": "BCB", "name": "x", "first_seen": None})


async def test_internal_hold_legit_freeze(c2):
    s, b = await post(c2, tr(2, 300))
    assert (b["decision"], b["matched_rules"], b["balance_after"]) == ("HOLD", ["R-H"], 1700)
    await post(c2, ev(3, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
    s, b = await post(c2, ev(4, "BILL_PAY", customer={**CUST, "id": "C-2"}, account_id="A-2", amount=300,
                             biller_category="GAS"))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 0      # the LEGIT verdict credited A-2
    s, b = await post(c2, tr(5, 1000, to="X-9", rail="NPSB"))
    assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["balance_after"] == 1700
    s, b = await post(c2, tr(6, 10, to="X-9", rail="NPSB"))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and "facts" not in b
    s, b = await post(c2, ev(7, "SALARY_CREDIT", customer=CUST, account_id="A-1", amount=50, source="ACME"))
    assert (b["decision"], b["balance_after"]) == ("APPROVE", 1750)    # money in still lands on a frozen account


def _h(seq, typ, minute, **kw):
    e = ev(seq, typ, **kw); e["ts"] = f"2026-12-10T22:{minute:02d}:00+06:00"
    return Hist(e, int(parse_ts(e["ts"]).timestamp()))


class S:
    avail = {"A-1": 500}
    fraud_payees = {"X-1"}


def test_features():
    cp = lambda a, first=None: {"account_id": a, "bank": "b", "name": "n", "first_seen": first}
    hist = [
        _h(2, "BENEFICIARY_ADD", 0, customer=CUST, beneficiary={"account_id": "X-1", "bank": "b", "name": "n"}),
        _h(3, "TRANSFER", 10, customer=CUST, account_id="A-7", amount=100, counterparty=cp("X-1")),
        _h(4, "TRANSFER", 20, customer=CUST, account_id="A-8", amount=100, counterparty=cp("X-1")),
        _h(5, "CARD_TXN", 25, customer=CUST, account_id="A-1", amount=80, card_id="K"),
        _h(6, "LOGIN", 30, customer=CUST, device_id="D1", success=False),
    ]
    cur = _h(7, "TRANSFER", 31, customer=CUST, account_id="A-1", amount=900, geo="Rajshahi",
             counterparty=cp("X-1", "2026-12-01"))
    f = lambda n: resolve_fact(n, cur.e, cur.t, hist, S)
    assert f("f.senders_15m") == 2            # A-8 (22:20) + current A-1; A-7 at 22:10 is outside 15 min
    assert f("f.payers_60m") == 2             # A-7, A-8, current excluded
    assert f("counterparty.mins_since_beneficiary_add") == 31
    assert f("counterparty.confirmed_fraud") is True
    assert f("counterparty.is_new") is False and f("counterparty.first_seen_days") == 9
    assert f("txn.geo_is_home") is False and f("txn.hour") == 22
    assert f("txn.amount_pct_of_monthly_avg") == 90
    assert f("account.balance") == 500
    assert f("f.out_count_10m") == 1 and f("f.out_sum_30m_inc") == 980
    assert f("f.card_30m") is None            # no card on a transfer -> missing
    assert f("f.mins_since_fail") == 1 and f("f.mins_since_login") is None
    assert f("f.failed_logins_45m") == 1 and f("f.failed_logins_50m") is None
    assert f("f.tr_max_60m") is None          # earlier transfers were from other accounts

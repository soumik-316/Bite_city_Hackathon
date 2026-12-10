"""Regression coverage for contract boundaries outside the public Night 0."""
import asyncio
import copy
import json

import pytest

from nw import compiler, engine
from nw.local_rules import parse
from nw.rules import RuleError, check_compiled, evaluate
from test_engine import START, bill, ev
from test_more import tr

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


@pytest.fixture
def send():
    engine.SESSIONS.pop("contract", None)

    async def deliver(event):
        return await engine.handle(json.dumps(dict(event, session_id="contract")).encode())

    return deliver


def opening():
    event = copy.deepcopy(START)
    event["config"]["rules"]["rules"] = []
    return event


async def test_ignored_fields_at_every_level(send):
    start = opening()
    assert (await send(start))[0] == 200
    copy_start = copy.deepcopy(start)
    copy_start["config"]["unused"] = {"night": 2}
    copy_start["config"]["accounts"][0]["other"] = ["skip"]
    copy_start["config"]["rules"]["default"]["debug"] = False
    assert await send(copy_start) == await send(start)
    original = bill(2, 120)
    status, body = await send(original)
    replay = dict(original, memo={"not": "a bill field"}, merchant={"category": "GROCERY"}, tag={"any": 1})
    replay["customer"] = dict(original["customer"], tags=["a", "b"])
    assert await send(replay) == (status, body)
    assert body["balance_after"] == 1880
    assert await send(dict(replay, amount=200)) == (409, {"error": "PAYLOAD_MISMATCH"})


async def test_unknown_data_does_not_become_a_fact(send, monkeypatch):
    async def translate(_):
        return {"when": {"fact": "event.merchant.country", "op": "eq", "value": "BD"},
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": True}

    monkeypatch.setattr(compiler, "compile_text", translate)
    start = copy.deepcopy(START)
    start["config"]["rules"]["rules"][0]["text"] = "test only: merchant country on bill"
    assert (await send(start))[0] == 200
    status, output = await send(dict(bill(2, 20), merchant={"country": "BD"}))
    assert (status, output["decision"], output["matched_rules"]) == (200, "APPROVE", [])


async def test_invalid_events_never_change_state(send):
    assert await send(dict(opening(), seq=3)) == (400, {"error": "INVALID_FIELD"})
    assert (await send(opening()))[0] == 200
    payment = bill(2, 100)
    start_time = opening()["ts"]
    assert await send(dict(payment, ts=start_time)) == (400, {"error": "INVALID_FIELD"})
    wrong_owner = dict(payment, customer=dict(payment["customer"], id="C-2"))
    assert await send(wrong_owner) == (400, {"error": "INVALID_FIELD"})
    assert await send(tr(2, 100, to="A-1")) == (400, {"error": "INVALID_FIELD"})
    assert (await send(payment))[1]["balance_after"] == 1900


@pytest.mark.parametrize("raw", [b"[]", b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}', b"\xff", b"["*2000+b"]"*2000])
async def test_malformed_json(raw):
    assert await engine.handle(raw) == (400, {"error": "MALFORMED_JSON"})


async def test_budget_expires_without_applying_queued_payment(send, monkeypatch):
    monkeypatch.setattr(engine, "WAIT_LIMIT_S", .15)
    assert (await send(opening()))[0] == 200
    # Seq 2 does not arrive until seq 3 has used up its request budget.
    slow = asyncio.create_task(send(bill(3, 800)))
    assert await slow == (504, {"error": "TIMEOUT"})
    assert (await send(bill(2, 50)))[1]["balance_after"] == 1950
    assert await send(bill(3, 800)) == (504, {"error": "TIMEOUT"})
    assert (await send(bill(4, 50)))[1]["balance_after"] == 1900


async def test_failed_initial_rule_preserves_accounts_and_default(send, monkeypatch):
    async def compile_fail(_):
        raise compiler.CompileError("bad model output")
    monkeypatch.setattr(compiler, "compile_text", compile_fail)
    start = copy.deepcopy(START)
    rules = start["config"]["rules"]
    rules["rules"][0]["text"] = "test only: failed initial translation"
    rules["default"] = {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}
    assert await send(start) == (200, ACK)          # 422 is never the expected answer
    assert await send(start) == (200, ACK)
    _, body = await send(bill(2, 100))
    assert (body["decision"], body["balance_after"]) == ("DECLINE", 2000)
    _stop_background()


def _stop_background():
    for task in list(engine._BACKGROUND):
        task.cancel()


def _rule(rid, text, priority=1):
    return {"id": rid, "priority": priority, "enabled": True, "text": text}


def _when_amount(n, decision, reason):
    return {"when": {"fact": "event.amount", "op": "gte", "value": n},
            "then": {"decision": decision, "reason": reason}, "stop": False}


async def test_rule_that_fails_first_is_retried_and_switched_in(send, monkeypatch):
    compiler._cache.clear()
    tries = []

    async def compile_text(text):
        if text == "fast":
            return _when_amount(1000, "DECLINE", "CARD_TESTING")
        tries.append(text)
        if len(tries) == 1:
            raise compiler.CompileError("simulated model failure")
        return _when_amount(500, "HOLD", "MULE_ACTIVITY")
    monkeypatch.setattr(compiler, "compile_text", compile_text)
    start = copy.deepcopy(START)
    start["config"]["rules"]["rules"] = [_rule("F", "fast", 1), _rule("S", "slow", 2)]
    assert await send(start) == (200, ACK)
    _, body = await send(bill(2, 600))              # only F is live yet
    assert (body["decision"], body["matched_rules"]) == ("APPROVE", [])
    session = engine.SESSIONS["contract"]
    for _ in range(60):
        if len(session.rules) == 2:
            break
        await asyncio.sleep(0.05)
    _, body = await send(bill(3, 600))              # S compiled on retry and is now live, in priority order
    assert (body["decision"], body["matched_rules"]) == ("HOLD", ["S"])
    assert [r["id"] for r in session.rules] == ["F", "S"]
    _stop_background()


async def test_update_keeps_previous_version_of_a_rule_until_it_compiles(send, monkeypatch):
    compiler._cache.clear()

    async def compile_text(text):
        if text == "old":
            return _when_amount(500, "HOLD", "MULE_ACTIVITY")
        raise compiler.CompileError("simulated model failure")
    monkeypatch.setattr(compiler, "compile_text", compile_text)
    start = copy.deepcopy(START)
    start["config"]["rules"]["rules"] = [_rule("R1", "old")]
    assert await send(start) == (200, ACK)
    update = ev(2, "RULES_UPDATE", rules={"version": "R2", "default": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
                                          "rules": [_rule("R1", "new wording"), _rule("R9", "brand new")]})
    assert await send(update) == (200, ACK)
    _, body = await send(bill(3, 600))              # R1's previous version still applies; R9 has none
    assert (body["decision"], body["matched_rules"]) == ("HOLD", ["R1"])
    _, body = await send(bill(4, 100))              # the update's own default is live
    assert (body["decision"], body["reason_codes"]) == ("DECLINE", ["MULE_ACTIVITY"])
    _stop_background()


@pytest.mark.parametrize("bad", [
    {"all": [], "any": []},
    {"fact": "event.amount", "op": "gt", "value": True},
    {"fact": "event.amount", "op": "gt", "value": 1.1},
    {"fact": "event.memo", "op": "contains_any", "value": ["ok", 1]},
    {"fact": "event.memo", "op": "in", "value": "not an array"},
    {"fact": "event.memo", "op": "neq"},
])
def test_invalid_model_conditions_are_rejected(bad):
    with pytest.raises(RuleError):
        check_compiled("test", {"when": bad, "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": True})


@pytest.mark.parametrize("value", ["", "UP, and then", "ক্যাশ  বোনাস", "  সংরক্ষণ  ", "7000", "freeze the account"])
def test_local_quoted_values_preserve_exact_content(value):
    text = f'If the memo is "{value}", decline it as mule activity, and keep checking the rest.'
    rule = parse(text)
    assert rule["when"]["value"] == value
    assert evaluate(rule["when"], lambda _: value)
    assert not evaluate(rule["when"], lambda _: value + " ")
    assert not rule["then"]["freeze"]


async def test_batch_retries_only_bad_items_and_shares_work(monkeypatch):
    compiler._cache.clear()
    monkeypatch.setattr(compiler, "_gemini", object())
    amounts = [701, 702, 703, 704, 705, 706, 707]
    calls = []

    async def chat(model, messages, budget, **kwargs):
        payload = json.loads(messages[-1]["content"].split("\n", 1)[1])
        calls.append(payload)
        await asyncio.sleep(0)
        out = {}
        for key, job in payload.items():
            n = int(job["text"].split()[-1].rstrip("."))
            if n == 704 and not job["feedback"]:
                continue
            out[key] = {"when": {"fact": "event.amount", "op": "gte", "value": n},
                        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"}, "stop": False}
        return json.dumps(out)

    monkeypatch.setattr(compiler, "_chat", chat)
    rules = [{"id": str(n), "priority": 1, "enabled": True, "text": f"test model-only rule {n}."} for n in amounts]
    ruleset = {"rules": list(reversed(rules)), "default": {"decision": "APPROVE", "reason": "NONE"}}
    one, two = await asyncio.gather(compiler.compile_ruleset(ruleset), compiler.compile_ruleset(ruleset))
    assert one == two
    assert [r["when"]["value"] for r in one[0]] == amounts
    assert sorted(map(len, calls)) == [1, 1, 3, 3]


async def test_fraud_verdict_marks_payee_after_approved_transfer(send, monkeypatch):
    async def translate(_):
        return {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": True}
    monkeypatch.setattr(compiler, "compile_text", translate)
    start = copy.deepcopy(START)
    start["config"]["rules"]["rules"][0]["text"] = "test only: confirmed fraud"
    assert (await send(start))[0] == 200
    transfer = tr(2, 100, to="X-9", rail="NPSB")
    assert (await send(transfer))[1]["decision"] == "APPROVE"
    for seq in (3, 4):
        assert (await send(ev(seq, "ANALYST_VERDICT", ref_seq=2, verdict="FRAUD")))[0] == 200
    status, body = await send(tr(5, 300, to="X-9", rail="NPSB"))
    assert (status, body["decision"], body["balance_after"], body["facts"]) == (200, "DECLINE", 1900, {"counterparty.confirmed_fraud": True})
    assert (await send(ev(6, "SESSION_END")))[0] == 200
    assert not engine.SESSIONS["contract"].history
    assert await send(transfer) == await send(dict(transfer, extra="ignored"))


async def test_hold_capacity_dhaka_midnight(send):
    start = copy.deepcopy(START)
    start["config"]["rules"]["rules"][0]["text"] = "If the amount is at least 1 Taka, hold it as mule activity, and keep checking the rest."
    assert (await send(start))[0] == 200
    for seq, timestamp, expected in [
        (2, "2026-12-10T23:59:58+06:00", "HOLD"),
        (3, "2026-12-10T23:59:59+06:00", "APPROVE"),
        (4, "2026-12-11T00:00:00+06:00", "HOLD"),
    ]:
        status, result = await send(dict(bill(seq, 100), ts=timestamp, received_at=timestamp))
        assert (status, result["decision"], result["balance_after"]) == (200, expected, 2000 - 100 * (seq-1))


@pytest.mark.parametrize(("condition", "fact", "op", "value"), [
    ("the hour in Dhaka is at least 23", "txn.hour", "gte", 23),
    ("the available account balance immediately before this event equals 80000 Taka", "account.balance", "eq", 80000),
    ("the customer was last active no more than 50 days ago", "event.customer.last_active_days", "lte", 50),
    ("the customer's age band is 60 or more", "event.customer.age_band", "eq", "60+"),
    ('the payee\'s bank is none of these: "Eastern Bank", "  ব্যাংক  "', "event.counterparty.bank", "not_in", ["Eastern Bank", "  ব্যাংক  "]),
    ("the largest amount among earlier transfers from the same account in the 90 minutes before this one is missing or null", "f.tr_max_90m", "is_missing", None),
])
def test_extended_local_parser(condition, fact, op, value):
    rule = parse(f"If {condition}, hold it as mule activity, and keep checking the rest.")
    assert rule["when"] == {"fact": fact, "op": op, "value": value}

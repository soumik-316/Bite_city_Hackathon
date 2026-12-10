"""Compiled-rule validation and evaluation (Rule Language §1.2-1.5)."""
from __future__ import annotations

import unicodedata
from typing import Any, Callable

from .features import is_num

DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE")
OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


class RuleError(Exception):
    pass


def _same_type(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if is_num(a) and is_num(b):
        return True
    return isinstance(a, str) and isinstance(b, str)


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def leaf(fv: Any, op: str, value: Any) -> bool:
    if op == "is_missing":
        return fv is None
    if fv is None:
        return False
    if op in ("eq", "neq"):
        if not _same_type(fv, value):
            return False
        return (fv == value) if op == "eq" else (fv != value)
    if op in ("gt", "gte", "lt", "lte"):
        if not (is_num(fv) and is_num(value)):
            return False
        return {"gt": fv > value, "gte": fv >= value, "lt": fv < value, "lte": fv <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        found = any(_same_type(fv, x) and fv == x for x in value)
        return found if op == "in" else not found
    if op == "contains_any":
        if not isinstance(fv, str) or not isinstance(value, list):
            return False
        f = _norm(fv)
        return any(isinstance(x, str) and _norm(x) in f for x in value)
    return False


def evaluate(cond: dict, fact: Callable[[str], Any]) -> bool:
    if "all" in cond:
        return all(evaluate(c, fact) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, fact) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], fact)
    return leaf(fact(cond["fact"]), cond["op"], cond.get("value"))


def collect_facts(cond: dict, out: list[str]) -> None:
    if "all" in cond:
        for c in cond["all"]:
            collect_facts(c, out)
    elif "any" in cond:
        for c in cond["any"]:
            collect_facts(c, out)
    elif "not" in cond:
        collect_facts(cond["not"], out)
    elif cond["fact"] not in out:
        out.append(cond["fact"])


def _check_cond(c: Any, depth: int = 0) -> dict:
    if not isinstance(c, dict) or depth > 12:
        raise RuleError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise RuleError(f"{k} must be a list")
        return {k: [_check_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": _check_cond(c["not"], depth + 1)}
    if not isinstance(c.get("fact"), str) or c.get("op") not in OPS:
        raise RuleError("bad leaf")
    return {"fact": c["fact"], "op": c["op"], "value": c.get("value")}


def check_compiled(rule_id: str, obj: Any) -> dict:
    """Validate/normalise an LLM- or hand-produced compiled rule."""
    if not isinstance(obj, dict):
        raise RuleError("not an object")
    then = obj.get("then")
    if not isinstance(then, dict) or then.get("decision") not in DECISIONS or then.get("reason") not in REASONS:
        raise RuleError("bad outcome")
    decision = then["decision"]
    freeze = bool(then.get("freeze", False)) and decision == "DECLINE"
    stop = obj.get("stop")
    if not isinstance(stop, bool):
        raise RuleError("bad stop")
    cond = _check_cond(obj.get("when"))
    facts: list[str] = []
    collect_facts(cond, facts)
    return {"id": rule_id, "when": cond,
            "then": {"decision": decision, "reason": then["reason"], "freeze": freeze},
            "stop": stop, "facts": facts}

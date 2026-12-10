"""Request validation (Problem Statement §7, §8.4). Each invalid event has exactly one problem."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}


class Bad(Exception):
    def __init__(self, code: str):
        self.code = code


def parse_ts(s: Any) -> Optional[datetime]:
    if not isinstance(s, str) or not TS_RE.match(s):
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _int(v): return isinstance(v, int) and not isinstance(v, bool)
def _pos(v): return _int(v) and v > 0
def _nonneg(v): return _int(v) and v >= 0
def _str(v): return isinstance(v, str) and not re.search(r"[\ud800-\udfff]", v)
def _bool(v): return isinstance(v, bool)
def _ts(v): return parse_ts(v) is not None
def _enum(*vals):
    s = set(vals)
    return lambda v: isinstance(v, str) and v in s
def _in(s): return lambda v: isinstance(v, str) and v in s
def _date_or_null(v):
    if v is None:
        return True
    try:
        return isinstance(v, str) and bool(re.match(r"^\d{4}-\d{2}-\d{2}$", v)) and datetime.strptime(v, "%Y-%m-%d") is not None
    except ValueError:
        return False


CUSTOMER = {"id": _str, "segment": _in(SEGMENTS), "age_band": _in(AGE_BANDS), "account_age_days": _nonneg,
            "last_active_days": _nonneg, "avg_monthly_out": _nonneg, "home_geo": _str}
COUNTERPARTY = {"account_id": _str, "bank": _str, "name": _str, "first_seen": _date_or_null}
BENEFICIARY = {"account_id": _str, "bank": _str, "name": _str}
MERCHANT = {"id": _str, "category": _str, "country": _str}
RULE = {"id": _str, "priority": _int, "enabled": _bool, "text": _str}
DECISION = {"decision": _enum("APPROVE", "HOLD", "DECLINE"),
            "reason": _enum("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
                            "DORMANT_REACTIVATION", "NONE")}
ACCOUNT = {"account_id": _str, "customer_id": _str, "balance": _int}

# a dict value is a nested object; ("list", schema) a list of objects; ("ruleset",) a ruleset
RULESET = {"version": _str, "default": DECISION, "rules": ("list", RULE)}
CONFIG = {"night_start": _ts, "night_end": _ts, "hold_capacity_per_hour": _nonneg, "gap_timeout_ms": _nonneg,
          "accounts": ("list", ACCOUNT), "rules": RULESET}

MONEY = {"customer": CUSTOMER, "account_id": _str, "amount": _pos}
TYPES: dict[str, dict] = {
    "ANALYST_VERDICT": {"ref_seq": _pos, "verdict": _enum("FRAUD", "LEGIT")},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    "BILL_PAY": {**MONEY, "biller_category": _str},
    "CARD_TXN": {**MONEY, "card_id": _str, "merchant": MERCHANT, "entry_mode": _enum("ONLINE", "POS")},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": _str, "new_device_id": _str},
    "LOGIN": {"customer": CUSTOMER, "device_id": _str, "geo": _str, "success": _bool},
    "MFS_CASHOUT": {**MONEY, "agent_id": _str, "geo": _str},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": _str, "method": _str},
    "REMITTANCE_IN": {**MONEY, "source_country": _str},
    "RULES_UPDATE": {"rules": RULESET},
    "SALARY_CREDIT": {**MONEY, "source": _str},
    "SESSION_END": {},
    "SESSION_START": {"config": CONFIG},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {**MONEY, "rail": _enum(*RAILS), "device_id": _str, "geo": _str, "counterparty": COUNTERPARTY},
}
# The Rule Language also reads a LOGIN amount and an MFS cash-out device when supplied.
OPTIONAL = {
    "LOGIN": {"amount": _int},
    "MFS_CASHOUT": {"memo": _str, "device_id": _str},
    "TRANSFER": {"memo": _str},
}
ENVELOPE = ("session_id", "seq", "type", "ts", "received_at")
MONEY_TYPES = {"BILL_PAY", "CARD_TXN", "MFS_CASHOUT", "REMITTANCE_IN", "SALARY_CREDIT", "TRANSFER"}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}


def _walk(obj: Any, schema: Any, mode: str, nullable_keys=("first_seen",)) -> None:
    """mode 'missing': raise MISSING_FIELD; mode 'invalid': raise INVALID_FIELD."""
    if isinstance(schema, tuple) and schema[0] == "list":
        if not isinstance(obj, list):
            if mode == "invalid":
                raise Bad("INVALID_FIELD")
            return
        for item in obj:
            _walk(item, schema[1], mode)
        return
    if isinstance(schema, dict):
        if not isinstance(obj, dict):
            if mode == "invalid":
                raise Bad("INVALID_FIELD")
            return
        for k, sub in schema.items():
            if k not in obj or (obj[k] is None and k not in nullable_keys):
                if mode == "missing":
                    raise Bad("MISSING_FIELD")
                continue
            if isinstance(sub, (dict, tuple)):
                _walk(obj[k], sub, mode)
            elif mode == "invalid" and not sub(obj[k]):
                raise Bad("INVALID_FIELD")


def validate_envelope(ev: dict) -> None:
    for k in ENVELOPE:
        if k not in ev or ev[k] is None:
            raise Bad("MISSING_FIELD")
    if not _str(ev["session_id"]) or not ev["session_id"] or not _pos(ev["seq"]) or not isinstance(ev["type"], str):
        raise Bad("INVALID_FIELD")
    if ev["type"] not in TYPES:
        raise Bad("UNKNOWN_TYPE")
    if not _ts(ev["ts"]) or not _ts(ev["received_at"]) or ev["received_at"] < ev["ts"]:
        raise Bad("INVALID_FIELD")


def _project(value: Any, schema: Any) -> Any:
    """Discard undocumented fields, keeping malformed known fields for validation."""
    if isinstance(schema, dict) and isinstance(value, dict):
        return {k: _project(value[k], sub) for k, sub in schema.items() if k in value}
    if isinstance(schema, tuple) and isinstance(value, list):
        return [_project(item, schema[1]) for item in value]
    return value


def project_event(ev: dict) -> dict:
    typ = ev["type"]
    return _project(ev, dict.fromkeys(ENVELOPE) | TYPES[typ] | OPTIONAL.get(typ, {}))


def validate_body(ev: dict, accounts: Optional[dict[str, str]]) -> None:
    schema = TYPES[ev["type"]]
    _walk(ev, schema, "missing")
    _walk(ev, schema, "invalid")
    for key, check in OPTIONAL.get(ev["type"], {}).items():
        if ev.get(key) is not None and not check(ev[key]):
            raise Bad("INVALID_FIELD")
    if ev["type"] == "SESSION_START":
        cfg = ev["config"]
        ids = [a["account_id"] for a in cfg["accounts"]]
        if len(set(ids)) != len(ids):
            raise Bad("INVALID_FIELD")
        if cfg["night_end"] < cfg["night_start"]:
            raise Bad("INVALID_FIELD")
        _unique_rule_ids(cfg["rules"])
    elif ev["type"] == "RULES_UPDATE":
        _unique_rule_ids(ev["rules"])
    if accounts is not None and ev["type"] in MONEY_TYPES:
        if ev["account_id"] not in accounts:
            raise Bad("UNKNOWN_ACCOUNT")
        if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
            payee = ev["counterparty"]["account_id"]
            if payee not in accounts:
                raise Bad("UNKNOWN_ACCOUNT")
            if payee == ev["account_id"]:
                raise Bad("INVALID_FIELD")
        if accounts[ev["account_id"]] != ev["customer"]["id"]:
            raise Bad("INVALID_FIELD")


def _unique_rule_ids(rs: dict) -> None:
    ids = [r["id"] for r in rs["rules"]]
    if len(set(ids)) != len(ids):
        raise Bad("INVALID_FIELD")

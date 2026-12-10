"""Keyword table: features (f.*) and built-in facts, computed from the night's history.

This module is the single source of truth for the table. compiler.py renders it into the
LLM prompt, so the engine and the compiler can never disagree about what a keyword means.
"""
from __future__ import annotations

from bisect import bisect_left
from operator import attrgetter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

DHAKA = timezone(timedelta(hours=6))
OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


def get_path(obj: Any, path: str) -> Any:
    """Dotted-path lookup; None when absent or null. Arrays are not addressable."""
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
        if obj is None:
            return None
    return obj


def tag(v: Any) -> tuple:
    """Type-strict identity: 1, True and "1" are all different values."""
    return (type(v).__name__, v)


def is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


@dataclass
class Hist:
    e: dict       # the event
    t: int        # epoch seconds of ts


@dataclass
class Spec:
    name: str
    agg: str                      # count | distinct | sum | max | last | mins
    types: tuple
    key: str
    window: Optional[int] = None  # minutes, both ends included
    inc: bool = False             # current event also counts if it qualifies
    field: Optional[str] = None
    filt: Optional[Callable[[dict], bool]] = None
    filt_desc: str = ""


FEATURES: dict[str, Spec] = {}


def _add(name, agg, types, key, window=None, inc=False, field=None, filt=None, filt_desc=""):
    FEATURES[name] = Spec(name, agg, tuple(types), key, window, inc, field, filt, filt_desc)


_FAIL = lambda e: e.get("success") is False
_OK = lambda e: e.get("success") is True
_AMT = lambda e: isinstance(e.get("amount"), int) and not isinstance(e.get("amount"), bool)

# ---- counts (current event never counts) ----
_add("f.bills_20m", "count", ["BILL_PAY"], "account_id", 20)
_add("f.card_30m", "count", ["CARD_TXN"], "card_id", 30)
_add("f.card_cnt_5m", "count", ["CARD_TXN"], "card_id", 5)
_add("f.card_count_10m", "count", ["CARD_TXN"], "card_id", 10)
_add("f.card_txn_15m", "count", ["CARD_TXN"], "card_id", 15)
_add("f.cash_count_60m", "count", ["MFS_CASHOUT"], "customer.id", 60)
_add("f.cashouts_10m", "count", ["MFS_CASHOUT"], "account_id", 10)
_add("f.dev_big_60m", "count", ["TRANSFER", "MFS_CASHOUT"], "device_id", 60,
     filt=lambda e: _AMT(e) and e["amount"] >= 10000, filt_desc="amount >= 10000")
_add("f.dev_fail_30m", "count", ["LOGIN"], "device_id", 30, filt=_FAIL, filt_desc="success == false")
_add("f.failed_25m", "count", ["LOGIN"], "customer.id", 25, filt=_FAIL, filt_desc="success == false")
for _n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{_n}m", "count", ["LOGIN"], "customer.id", _n, filt=_FAIL, filt_desc="success == false")
_add("f.out_cnt_60m", "count", OUT4, "account_id", 60)
for _n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{_n}m", "count", OUT4, "account_id", _n)
_add("f.small_card_10m", "count", ["CARD_TXN"], "card_id", 10,
     filt=lambda e: _AMT(e) and e["amount"] <= 100, filt_desc="amount <= 100")

# ---- distinct counts ----
_add("f.agents_90m", "distinct", ["MFS_CASHOUT"], "account_id", 90, inc=True, field="agent_id")
_add("f.cp_senders_30m", "distinct", ["TRANSFER"], "counterparty.account_id", 30, inc=True, field="account_id")
_add("f.dev_people_60m", "distinct", ["LOGIN", "TRANSFER"], "device_id", 60, field="customer.id")
_add("f.devices_60m", "distinct", ["LOGIN"], "customer.id", 60, field="device_id")
_add("f.payers_60m", "distinct", ["TRANSFER"], "counterparty.account_id", 60, field="account_id")
_add("f.senders_15m", "distinct", ["TRANSFER"], "counterparty.account_id", 15, inc=True, field="account_id")
_add("f.senders_to_cp_60m", "distinct", ["TRANSFER"], "counterparty.account_id", 60, inc=True, field="account_id")

# ---- sums ----
_add("f.cust_amt_60m", "sum", ["TRANSFER", "LOGIN"], "customer.id", 60, field="amount")
_add("f.out_new_sum_90m", "sum", ["TRANSFER"], "account_id", 90, field="amount",
     filt=lambda e: get_path(e, "counterparty.first_seen") is None, filt_desc="counterparty.first_seen missing/null")
_add("f.out_sum_30m_inc", "sum", OUT4, "account_id", 30, inc=True, field="amount")
for _n in (15, 30, 60, 90):
    _add(f"f.out_sum_{_n}m", "sum", OUT4, "account_id", _n, field="amount")

# ---- maxima (missing if none) ----
_add("f.card_max_120m", "max", ["CARD_TXN"], "card_id", 120, inc=True, field="amount")
_add("f.card_max_30m", "max", ["CARD_TXN"], "card_id", 30, field="amount")
_add("f.cash_max_45m", "max", ["MFS_CASHOUT"], "account_id", 45, field="amount")
_add("f.tr_max_60m", "max", ["TRANSFER"], "account_id", 60, field="amount")

# ---- latest earlier event's value ----
_add("f.last_memo", "last", ["TRANSFER"], "account_id", field="memo")
_add("f.last_out_memo", "last", ["TRANSFER", "MFS_CASHOUT"], "account_id", field="memo")
_add("f.last_reset_method", "last", ["PASSWORD_RESET"], "customer.id", field="method")
_add("f.new_device", "last", ["DEVICE_CHANGE"], "customer.id", field="new_device_id")

# ---- whole minutes since latest earlier event ----
_add("f.mins_since_device_change", "mins", ["DEVICE_CHANGE"], "customer.id")
_add("f.mins_since_fail", "mins", ["LOGIN"], "customer.id", filt=_FAIL, filt_desc="success == false")
_add("f.mins_since_login", "mins", ["LOGIN"], "customer.id", filt=_OK, filt_desc="success == true")
_add("f.mins_since_out", "mins", OUT4, "account_id")
_add("f.mins_since_reset", "mins", ["PASSWORD_RESET"], "customer.id")
_add("f.mins_since_sim_swap", "mins", ["SIM_SWAP"], "customer.id")

BUILTINS = (
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
)


def compute_feature(spec: Spec, cur: dict, cur_t: int, history: list[Hist]) -> Any:
    kv = get_path(cur, spec.key)
    if kv is None:
        return None                       # current event has no value at the key -> missing
    ktag = tag(kv)
    types = spec.types
    filt = spec.filt

    def match(e: dict) -> bool:
        if e.get("type") not in types:
            return False
        if filt is not None and not filt(e):
            return False
        v = get_path(e, spec.key)
        return v is not None and tag(v) == ktag

    if spec.agg in ("mins", "last"):
        for h in reversed(history):
            if match(h.e):
                if spec.agg == "mins":
                    return (cur_t - h.t) // 60
                return get_path(h.e, spec.field)
        return None

    lo = cur_t - spec.window * 60
    first = bisect_left(history, lo, key=attrgetter("t"))
    items = [h.e for h in history[first:] if h.t <= cur_t and match(h.e)]
    if spec.inc and match(cur):
        items.append(cur)

    if spec.agg == "count":
        return len(items)
    if spec.agg == "distinct":
        return len({tag(v) for v in (get_path(e, spec.field) for e in items) if v is not None})
    amounts = [e["amount"] for e in items if _AMT(e)]
    if spec.agg == "sum":
        return sum(amounts)
    if spec.agg == "max":
        return max(amounts) if amounts else None
    raise ValueError(spec.agg)


def dhaka_dt(t: int) -> datetime:
    return datetime.fromtimestamp(t, DHAKA)


def compute_builtin(name: str, cur: dict, cur_t: int, history: list[Hist], sess: Any) -> Any:
    if cur.get("type") not in OUT4:
        return None
    if name == "account.balance":
        return sess.avail.get(cur.get("account_id"))
    if name == "txn.hour":
        return dhaka_dt(cur_t).hour
    if name == "txn.geo_is_home":
        geo = cur.get("geo")
        home = get_path(cur, "customer.home_geo")
        return None if geo is None or home is None else geo == home
    if name == "txn.amount_pct_of_monthly_avg":
        amt, avg = cur.get("amount"), get_path(cur, "customer.avg_monthly_out")
        if not is_num(amt) or not is_num(avg):
            return None
        return (int(amt) * 100) // max(1, int(avg))
    if cur.get("type") != "TRANSFER":
        return None
    cp = cur.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return None
        try:
            return (dhaka_dt(cur_t).date() - date.fromisoformat(fs)).days
        except (ValueError, TypeError):
            return None
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in sess.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        cid, acct = get_path(cur, "customer.id"), cp.get("account_id")
        for h in reversed(history):
            if (h.e.get("type") == "BENEFICIARY_ADD" and get_path(h.e, "customer.id") == cid
                    and get_path(h.e, "beneficiary.account_id") == acct):
                return (cur_t - h.t) // 60
        return None
    return None


def resolve_fact(name: str, cur: dict, cur_t: int, history: list[Hist], sess: Any) -> Any:
    """Value of a keyword for the current event; None = missing (unknown keywords are missing)."""
    if name.startswith("event."):
        return get_path(cur, name[6:])
    if name.startswith("f."):
        spec = FEATURES.get(name)
        return compute_feature(spec, cur, cur_t, history) if spec else None
    if name in BUILTINS:
        return compute_builtin(name, cur, cur_t, history, sess)
    return None


def describe(spec: Spec) -> str:
    w = f" in the {spec.window} minutes before this event (both ends included)" if spec.window else ""
    ty = "/".join(spec.types)
    flt = f" where {spec.filt_desc}" if spec.filt_desc else ""
    cur = "current event ALSO counts if it qualifies" if spec.inc else "current event does NOT count"
    what = {
        "count": "number of earlier",
        "distinct": f"number of distinct event.{spec.field} among earlier",
        "sum": "sum of event.amount over earlier",
        "max": "largest event.amount among earlier",
        "last": f"event.{spec.field} of the latest earlier",
        "mins": "whole minutes (rounded down) from the latest earlier",
    }[spec.agg]
    tail = {"count": "; 0 if none", "distinct": "; 0 if none", "sum": "; 0 if none",
            "max": "; missing if none", "last": "; missing if none or if it has no value",
            "mins": "; missing if none"}[spec.agg]
    if spec.agg in ("mins", "last"):
        w = ""
        cur = ""
    return f"{spec.name}: {what} {ty} events{flt} with the same {spec.key}{w}" + (f" ({cur})" if cur else "") + tail

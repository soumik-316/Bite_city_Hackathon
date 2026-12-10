"""Worked examples for the compiler prompt. The first three are the official Night 0 rules (Rule Language §1.7);
the rest are written in the desk's conventions to cover operators, nesting, types and the trickier keywords."""
import json

EXAMPLES = [
    ("If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid "
     "before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or "
     "more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this "
     "one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
     {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                       {"fact": "counterparty.is_new", "op": "eq", "value": True},
                       {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                                {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
      "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}),
    ("Decline it as an account takeover and freeze the account when three things come together: the customer's latest "
     "SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either "
     "the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS "
     "cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any "
     "further rules.",
     {"when": {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                       {"fact": "counterparty.is_new", "op": "eq", "value": True},
                       {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                                {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
      "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}),
    ("If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was "
     "swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"when": {"all": [{"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                       {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
      "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}),
    ("Hold it for the analysts as mule activity and keep checking the rest if the payee's account has received "
     "transfers from 3 or more different sending accounts in the 15 minutes before this one, counting this transfer, "
     "and it is not the case that both the transfer is sent by INTERNAL transfer and the customer is a business "
     "customer.",
     {"when": {"all": [{"fact": "f.senders_15m", "op": "gte", "value": 3},
                       {"not": {"all": [{"fact": "event.rail", "op": "eq", "value": "INTERNAL"},
                                        {"fact": "event.customer.segment", "op": "eq", "value": "BUSINESS"}]}}]},
      "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}),
    ("When the memo contains any of these, ignoring case: \"invest\", \"bonus\", \"লটারি\", and the customer is aged 60 "
     "or more, decline it as a social engineering scam and keep checking the rest.",
     {"when": {"all": [{"fact": "event.memo", "op": "contains_any", "value": ["invest", "bonus", "লটারি"]},
                       {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}]},
      "then": {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False}, "stop": False}),
    ("Decline it as card testing, freeze the account and don't check any further rules if any one of these holds: this "
     "card already made 3 or more card payments of 100 Taka or less in the 10 minutes before this one; the merchant's "
     "country is none of these: \"BD\"; the largest card payment on this card in the 120 minutes before this one, "
     "this payment included, is more than 20000.",
     {"when": {"any": [{"fact": "f.small_card_10m", "op": "gte", "value": 3},
                       {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
                       {"fact": "f.card_max_120m", "op": "gt", "value": 20000}]},
      "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True}, "stop": True}),
    ("If the memo of this account's latest earlier transfer is missing or null and the amount is equal to the string "
     "\"7000\", approve it with no fraud reason and don't check any further rules.",
     {"when": {"all": [{"fact": "f.last_memo", "op": "is_missing", "value": None},
                       {"fact": "event.amount", "op": "eq", "value": "7000"}]},
      "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": True}),
    ("Hold it as a dormant reactivation and keep checking the rest when all of these are true: the customer was last "
     "active 180 or more days ago, the hour of the event is less than 6, the customer's segment is one of an empty "
     "list of values, which is never true, and the customer's risk score is more than 80.",
     {"when": {"all": [{"fact": "event.customer.last_active_days", "op": "gte", "value": 180},
                       {"fact": "txn.hour", "op": "lt", "value": 6},
                       {"fact": "event.customer.segment", "op": "in", "value": []},
                       {"fact": "f.risk_score", "op": "gt", "value": 80}]},
      "then": {"decision": "HOLD", "reason": "DORMANT_REACTIVATION", "freeze": False}, "stop": False}),
    ("Approve it with no fraud reason, and keep checking the rest, when all of an empty list of conditions are met, "
     "which is always true.",
     {"when": {"all": []}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": False}),
    ("Decline it as mule activity and keep checking the rest if either the bank's analysts have confirmed this payee "
     "as a fraudster, or both the customer added this payee as a beneficiary 30 minutes ago or less and the amount is "
     "at least 200 percent of the customer's average monthly outgoing amount.",
     {"when": {"any": [{"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                       {"all": [{"fact": "counterparty.mins_since_beneficiary_add", "op": "lte", "value": 30},
                                {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 200}]}]},
      "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}),
]


def render() -> str:
    return "\n\n".join(f"TEXT: {t}\nJSON: {json.dumps(j, ensure_ascii=False)}" for t, j in EXAMPLES)

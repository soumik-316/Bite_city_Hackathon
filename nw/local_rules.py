"""Parse a conservative subset of desk English. Unrecognised sentences go to the model."""
import re

from .checks import QUOTED, read_outcome
from .validation import RAILS, SEGMENTS


NUMBER = r"(-?[0-9]+)"
OPS = {"at least": "gte", "more than": "gt", "less than": "lt", "no more than": "lte",
       "or more": "gte", "or less": "lte"}
OUT = r"outgoing payments? \((?:a |transfers?,? )(?:transfer, )?mfs cash-outs?, card payments? or bill payments?\)"


def leaf(fact, op, value):
    return {"fact": fact, "op": op, "value": value}


TEXT_FIELDS = {
    "the memo": "event.memo",
    "the merchant's category": "event.merchant.category",
    "the merchant's country": "event.merchant.country",
    "the biller category": "event.biller_category",
    "the payee's name": "event.counterparty.name",
    "the payee's bank": "event.counterparty.bank",
    "the customer's home city": "event.customer.home_geo",
}
TEXT_FIELD = "|".join(map(re.escape, TEXT_FIELDS))
QUOTE_REF = r"§([0-9]+)§"


def text_condition(text, quotes):
    match = re.fullmatch(rf"({TEXT_FIELD}) (?:is|equals|is not equal to|is something other than) (?:the string )?{QUOTE_REF}", text)
    if match:
        op = "neq" if " not " in text or " other than " in text else "eq"
        return leaf(TEXT_FIELDS[match[1]], op, quotes[int(match[2])])
    match = re.fullmatch(rf"({TEXT_FIELD}) is missing or null", text)
    if match:
        return leaf(TEXT_FIELDS[match[1]], "is_missing", None)
    match = re.fullmatch(rf"({TEXT_FIELD}) (contains any of these, ignoring case|is one of these|is none of these): (.+)", text)
    if match and re.fullmatch(r"§[0-9]+§(?:(?:, (?:and )?| and )§[0-9]+§)*", match[3]):
        op = {"contains any of these, ignoring case": "contains_any",
              "is one of these": "in", "is none of these": "not_in"}[match[2]]
        return leaf(TEXT_FIELDS[match[1]], op, [quotes[int(i)] for i in re.findall(QUOTE_REF, match[3])])
    return None



NUMERIC_FIELDS = {
    "the amount": "event.amount",
    "amount": "event.amount",
    "the available account balance immediately before this event": "account.balance",
    "the available balance": "account.balance",
    "the hour in dhaka": "txn.hour",
    "the amount as a percentage of the customer's monthly outgoing average": "txn.amount_pct_of_monthly_avg",
}
NUMERIC_FIELD = "|".join(map(re.escape, NUMERIC_FIELDS))


def atom(text, quotes):
    if text.startswith("it is not the case that "):
        inner = atom(text.removeprefix("it is not the case that "), quotes)
        return {"not": inner} if inner is not None else None
    if text == "all of an empty list of conditions are met, which is always true":
        return {"all": []}
    if text == "any one of an empty list of conditions is met, which is never true":
        return {"any": []}
    text_rule = text_condition(text, quotes)
    if text_rule is not None:
        return text_rule
    rail = re.fullmatch(r"(?:the transfer is |it is |it's )?sent by ([a-z]+)", text)
    if rail and rail[1].upper() in RAILS:
        return leaf("event.rail", "eq", rail[1].upper())
    segment = re.fullmatch(r"the customer is (.+)", text)
    if segment:
        value = segment[1].upper().replace(" ", "_")
        if value in SEGMENTS:
            return leaf("event.customer.segment", "eq", value)

    match = re.fullmatch(rf"({NUMERIC_FIELD}) (?:is|equals) (?:(at least|no more than|more than|less than) )?"
                         + NUMBER + r"(?: taka)?(?: (or more|or less))?", text)
    if match:
        subject, prefix, n, suffix = match.groups()
        if prefix and suffix:
            return None
        return leaf(NUMERIC_FIELDS[subject], OPS.get(prefix or suffix, "eq"), int(n))
    match = re.fullmatch(r"the customer was last active (more than|less than|at least|no more than) " + NUMBER
                         + r" days ago", text)
    if match:
        return leaf("event.customer.last_active_days", OPS[match[1]], int(match[2]))
    if text in ("the customer's age band is 60 or more", "the customer is aged 60 or more"):
        return leaf("event.customer.age_band", "eq", "60+")
    match = re.fullmatch(r"the largest amount among earlier transfers from the same account in the "
                         + NUMBER + r" minutes before this one is missing or null", text)
    if match:
        return leaf(f"f.tr_max_{int(match[1])}m", "is_missing", None)
    match = re.fullmatch(r"(?:the customer's (?:latest )?sim swap was|(?:the customer's|their) sim was swapped) "
                         + NUMBER + r" minutes ago or less", text)
    if match:
        return leaf("f.mins_since_sim_swap", "lte", int(match[1]))
    if re.fullmatch(r"it's a transfer to a payee (?:they have|this customer has) never paid before", text):
        return leaf("counterparty.is_new", "eq", True)
    match = re.fullmatch(r"the customer has failed to log in " + NUMBER + r" or more times in the "
                         + NUMBER + r" minutes before this event", text)
    if match:
        return leaf(f"f.failed_logins_{int(match[2])}m", "gte", int(match[1]))
    match = re.fullmatch(r"(?:the account has already sent|this account already made) (at least )?"
                         + NUMBER + r"( or more)? " + OUT + r" in the " + NUMBER + r" minutes before this one", text)
    if match and bool(match[1]) != bool(match[3]):
        return leaf(f"f.out_count_{int(match[4])}m", "gte", int(match[2]))
    return None


def condition(text, quotes):
    direct = atom(text, quotes)
    if direct is not None:
        return direct
    if text.startswith("it is not the case that "):
        inner = condition(text.removeprefix("it is not the case that "), quotes)
        return {"not": inner} if inner is not None else None
    for prefix in ("both ", "all of these: "):
        text = text.removeprefix(prefix)
    # The grouped alternatives follow every required conjunct in this subset.
    text = text.replace(", and on top of both of those either ", ", and either ")
    parts = re.split(r"(?:, (?:and )?| and (?=either |the |their |this |it's ))(?![^()]*\))", text)
    nodes = []
    for part in parts:
        part = part.removeprefix("and ")
        if part.startswith("either "):
            choices = re.split(r" or (?=(?:the |this |it's |their ))", part[7:])
            values = [atom(choice, quotes) for choice in choices]
            if len(values) != 2 or None in values:
                return None
            nodes.append({"any": values})
        else:
            value = atom(part, quotes)
            if value is None:
                return None
            nodes.append(value)
    return nodes[0] if len(nodes) == 1 else {"all": nodes}


def parse(text):
    if "§" in text:
        return None
    quotes = []

    def save_quote(match):
        quotes.append(match[1] if match[1] is not None else match[2])
        return f"§{len(quotes) - 1}§"

    words = " ".join(QUOTED.sub(save_quote, text).lower().replace("’", "'").split()).rstrip(".")
    if words.startswith("if "):
        marks = re.split(r", (?:then )?(?=(?:decline|approve|hold) it\b)", words[3:], maxsplit=1)
        if len(marks) != 2:
            return None
        predicate, outcome = marks
    elif " when three things come together: " in words:
        outcome, predicate = words.split(" when three things come together: ", 1)
        predicate, sep, tail = predicate.partition(". once that matches, ")
        if not sep:
            return None
        outcome += ", and " + tail
    else:
        return None
    if not re.fullmatch(r"(?:approve|decline|hold) it(?: for the analysts)? (?:as (?:an account takeover|mule activity|"
                        r"a social engineering scam|card testing|a dormant reactivation)|with no fraud reason)"
                        r"(?:(?:,| and) freeze the account)?,? and (?:don't check any further rules|keep checking the rest)", outcome):
        return None
    when = condition(predicate, quotes)
    if when is None:
        return None
    result = read_outcome(outcome)
    stop = result.pop("stop")
    return {"when": when, "then": result, "stop": stop}

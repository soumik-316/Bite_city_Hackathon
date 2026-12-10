"""Parse a conservative subset of desk English. Unrecognised sentences go to the model."""
import re

from .checks import read_outcome
from .validation import RAILS, SEGMENTS


NUMBER = r"(-?[0-9]+)"
OPS = {"at least": "gte", "more than": "gt", "less than": "lt", "no more than": "lte",
       "or more": "gte", "or less": "lte"}
OUT = r"outgoing payments? \((?:a |transfers?,? )(?:transfer, )?mfs cash-outs?, card payments? or bill payments?\)"


def leaf(fact, op, value):
    return {"fact": fact, "op": op, "value": value}


def atom(text):
    rail = re.fullmatch(r"(?:the transfer is |it is |it's )?sent by ([a-z]+)", text)
    if rail and rail[1].upper() in RAILS:
        return leaf("event.rail", "eq", rail[1].upper())
    segment = re.fullmatch(r"the customer is (.+)", text)
    if segment:
        value = segment[1].upper().replace(" ", "_")
        if value in SEGMENTS:
            return leaf("event.customer.segment", "eq", value)

    match = re.fullmatch(r"(?:the )?amount is (?:(at least|no more than|more than|less than) )?"
                         + NUMBER + r"(?: taka)?(?: (or more|or less))?", text)
    if match:
        prefix, n, suffix = match.groups()
        if prefix and suffix:
            return None
        return leaf("event.amount", OPS.get(prefix or suffix, "eq"), int(n))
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


def condition(text):
    # The grouped alternatives follow every required conjunct in this subset.
    text = text.replace(", and on top of both of those either ", ", and either ")
    parts = re.split(r"(?:, (?:and )?| and (?=either |the |their |this |it's ))(?![^()]*\))", text)
    nodes = []
    for part in parts:
        part = part.removeprefix("and ")
        if part.startswith("either "):
            choices = re.split(r" or (?=(?:the |this |it's |their ))", part[7:])
            values = [atom(choice) for choice in choices]
            if len(values) != 2 or None in values:
                return None
            nodes.append({"any": values})
        else:
            value = atom(part)
            if value is None:
                return None
            nodes.append(value)
    return nodes[0] if len(nodes) == 1 else {"all": nodes}


def parse(text):
    words = " ".join(text.lower().replace("’", "'").split()).rstrip(".")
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
    when = condition(predicate)
    if when is None:
        return None
    result = read_outcome(outcome)
    stop = result.pop("stop")
    return {"when": when, "then": result, "stop": stop}

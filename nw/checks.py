"""Deterministic checks on an LLM-compiled rule, using the desk's fixed conventions (Rule Language §1.7).

- The outcome words are fixed ("approve/hold/decline", the reason phrases, "freeze the account",
  "don't check any further rules" / "keep checking the rest"), so we read them straight from the text
  and override the model when the text is unambiguous.
- Numbers are always digits and open-text values are always double-quoted, so every number and quoted
  string in the text must show up in the compiled rule, and vice versa. Violations are fed back to the
  model for a corrected answer.
"""
from __future__ import annotations

import re
from typing import Any, Iterator

from .features import BUILTINS, FEATURES

_QUOTE = re.compile(r'"([^"]*)"|“([^”]*)”')
_NUM = re.compile(r"(?<![\w.+\-])-?\d+(?![\w+]|[.\-]\d)")
_ENUMLIKE = re.compile(r"^[A-Z0-9_+\-]+$")

_DECISIONS = (("APPROVE", r"\bapprov(?:e|es|ed|ing|al)\b"),
              ("HOLD", r"\bhold(?:ing)?\s+(?:it|this|that|the)\b|\bon\s+hold\b|\bheld\b"),
              ("DECLINE", r"\bdeclin(?:e|es|ed|ing)\b"))
_REASONS = (("ACCOUNT_TAKEOVER", r"account[\s-]+takeover"),
            ("MULE_ACTIVITY", r"mule[\s-]+activity"),
            ("SOCIAL_ENGINEERING_SCAM", r"social[\s-]+engineering[\s-]+scam"),
            ("CARD_TESTING", r"card[\s-]+testing"),
            ("DORMANT_REACTIVATION", r"dormant[\s-]+reactivation"),
            ("NONE", r"no[\s-]+fraud[\s-]+reason"))


def quoted(text: str) -> list[str]:
    return [m.group(1) if m.group(1) is not None else m.group(2) for m in _QUOTE.finditer(text)]


def unquoted(text: str) -> str:
    return _QUOTE.sub(" ", text)


def leaves(cond: Any) -> Iterator[dict]:
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond and isinstance(cond[k], list):
            for c in cond[k]:
                yield from leaves(c)
            return
    if "not" in cond:
        yield from leaves(cond["not"])
        return
    if "fact" in cond:
        yield cond


def _values(leaf: dict) -> list:
    if leaf.get("op") == "is_missing":
        return []
    v = leaf.get("value")
    return v if isinstance(v, list) else [v]


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def read_outcome(text: str) -> dict:
    """Outcome parts the text states unambiguously (absent key = could not tell)."""
    t = unquoted(text).lower().replace("’", "'")
    out: dict = {}
    dec = {d for d, rx in _DECISIONS if re.search(rx, t)}
    if len(dec) == 1:
        out["decision"] = dec.pop()
    rea = {r for r, rx in _REASONS if re.search(rx, t)}
    if len(rea) == 1:
        out["reason"] = rea.pop()
    out["freeze"] = bool(re.search(r"\bfr(?:eez|oz)", t))
    stop = bool(re.search(r"further\s+rules?", t))
    cont = bool(re.search(r"\b(?:check|checking|checks|evaluat\w*|look\w*\s+at)\s+the\s+rest\b|\bkeep\s+going\b", t))
    if stop != cont:
        out["stop"] = stop
    return out


def apply_outcome(text: str, obj: dict) -> None:
    """Overwrite the model's then/stop with what the fixed outcome words say."""
    o = read_outcome(text)
    then = obj.get("then")
    if not isinstance(then, dict):
        then = obj["then"] = {}
    for k in ("decision", "reason"):
        if k in o:
            then[k] = o[k]
    then["freeze"] = o["freeze"] and then.get("decision") == "DECLINE"
    if "stop" in o:
        obj["stop"] = o["stop"]


def problems(text: str, obj: dict) -> list[str]:
    """Mismatches between the text and the compiled condition, phrased as feedback for the model."""
    out: list[str] = []
    ls = list(leaves(obj.get("when")))
    facts = [lf.get("fact") for lf in ls]

    # facts
    for f in facts:
        if not isinstance(f, str):
            out.append("a leaf has no fact name")
        elif f.startswith("event.") or f in BUILTINS or f in FEATURES:
            continue
        elif f.startswith("f."):
            continue        # possibly an undefined feature on purpose (counts as missing)
        else:
            out.append(f'"{f}" is not a keyword: event fields must be written "event.<path>", '
                       f"features \"f.<name>\", built-ins exactly as listed")

    # numbers
    text_nums = {int(x) for x in _NUM.findall(unquoted(text))}
    used_nums = {v for lf in ls for v in _values(lf) if _is_int(v)}
    allowed = set(used_nums)
    for lf in ls:            # enum strings such as "60+" or "18-25" are spoken with digits ("aged 60 or more")
        for v in _values(lf):
            if isinstance(v, str) and _ENUMLIKE.match(v):
                allowed |= {int(x) for x in re.findall(r"\d+", v)}
    for f in facts:
        if isinstance(f, str):
            allowed |= {int(x) for x in re.findall(r"_(\d+)m(?:_|$)", f)}
            spec = FEATURES.get(f)
            if spec and spec.filt_desc:
                allowed |= {int(x) for x in re.findall(r"\d+", spec.filt_desc)}
            if spec and spec.window:
                allowed.add(spec.window)
    for n in sorted(used_nums - text_nums):
        out.append(f"the value {n} does not appear in the text")
    for n in sorted(text_nums - allowed):
        out.append(f"the number {n} in the text is not used by any leaf (as a value or as the feature's window/filter)")

    # strings
    q = quoted(text)
    used_str = [v for lf in ls for v in _values(lf) if isinstance(v, str)]
    for s in q:
        if s not in used_str:
            out.append(f'the quoted text "{s}" is not used as an exact string value')
    for s in used_str:
        if s not in q and not _ENUMLIKE.match(s):
            out.append(f'the string value "{s}" is not quoted in the text and is not a published enum value')
    return out

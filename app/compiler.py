"""Compile spoken English rule texts into exact rules with an LLM.

Token-frugal for free tiers: one request per batch of uncached texts, models tried in order
(fall through on rate limit / error), results cached by exact text.
"""
import asyncio
import json
import logging
import os
import re
import time

import httpx

from .keywords import ALL_KEYWORDS

log = logging.getLogger("compiler")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODELS = [m.strip() for m in os.environ.get(
    "MODELS",
    "groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b,groq:qwen/qwen3.8-27b,"
    "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free").split(",") if m.strip()]
REASONING_EFFORT = os.environ.get("REASONING_EFFORT", "low")
CALL_TIMEOUT = float(os.environ.get("CALL_TIMEOUT", "30"))
CACHE_FILE = os.environ.get("COMPILE_CACHE", os.path.join(os.path.dirname(__file__), "..", "compile_cache.json"))

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

SYSTEM_PROMPT = r"""
Compile each spoken English bank fraud rule into exact JSON. Reply with ONLY: {"rules":[<rule for text 1>, <rule for text 2>, ...]} in input order.
rule = {"when": cond, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": R, "freeze": bool, "stop": bool}
cond = {"fact": keyword, "op": op, "value": v} | {"all":[cond,...]} | {"any":[cond,...]} | {"not": cond}
op: eq neq gt gte lt lte in not_in contains_any is_missing
R: ACCOUNT_TAKEOVER "as an account takeover" | MULE_ACTIVITY "as mule activity" | SOCIAL_ENGINEERING_SCAM "as a social engineering scam" | CARD_TESTING "as card testing" | DORMANT_REACTIVATION "as a dormant reactivation" | NONE "with no fraud reason"
"approve it"=APPROVE, "hold it (for the analysts)"=HOLD, "decline it"=DECLINE. freeze=true only if "freeze the account". stop: "don't check any further rules"=true, "keep checking the rest"=false.

CONVENTIONS (exact)
- "X or more"/"at least X"=gte; "X or less"/"no more than X"=lte; "more than X"=gt; "less than X"=lt.
- "is not equal to"/"is something other than"=neq. "it is not the case that ..."={"not":...} over exactly that group. "is missing or null"=is_missing (value null).
- "is one of"=in; "is none of"=not_in (array, even one element); "contains any of these, ignoring case: ..."=contains_any. Empty lists said explicitly -> []. "all of an empty list of conditions"={"all":[]}; "any one of an empty list of conditions"={"any":[]}.
- "both A and B"/"all of these"/"N things"/"three things come together"=all; "either A or B"/"any one of these"=any. Conditions joined by "and" = all. Keep nesting exactly as spoken.
- Copy numbers exactly. Quoted strings exactly (case, spaces, Bangla), no quotes.
- Types: true/false/null. Named type wins: "the number 1"->1, "the string \"7000\""->"7000". Never coerce.
- Enums in plain words: rail NPSB|BEFTN|RTGS|INTERNAL ("sent by RTGS"); segment STUDENT|SALARIED|BUSINESS|ELDERLY|EXPAT_FAMILY|GENERAL ("elderly customers"->"ELDERLY"); age_band "18-25"|"26-35"|"36-45"|"46-59"|"60+" ("aged 60 or more"-> age_band eq "60+"); entry_mode ONLINE|POS ("at a point of sale"->"POS"); verdict FRAUD|LEGIT; event types TRANSFER MFS_CASHOUT CARD_TXN BILL_PAY SALARY_CREDIT REMITTANCE_IN LOGIN DEVICE_CHANGE SIM_SWAP PASSWORD_RESET BENEFICIARY_ADD ANALYST_VERDICT.
- Encode every part said, nothing extra. The text decides even if it looks wrong.
- "a transfer to a payee they have never paid before" = counterparty.is_new eq true (no event.type check). Use event.type only when the text restricts the event kind by itself.
- Something not in the table (a risk score, a window not listed e.g. failed logins in 15 minutes) -> fact "undefined.<name>", still encode the comparison. Never substitute a near match.
- "the memo" = event.memo (this event); f.last_memo / f.last_out_memo only for the memo of an EARLIER payment.

KEYWORDS (write them exactly, with the "event." / "f." prefix)
Event fields: event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band, event.customer.account_age_days, event.customer.last_active_days (days since last active), event.customer.avg_monthly_out, event.customer.home_geo, event.geo (where made), event.device_id, event.rail, event.memo, event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.agent_id, event.card_id, event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode, event.biller_category, event.source (salary payer), event.source_country (remittance origin), event.success (login worked), event.old_device_id, event.new_device_id, event.method (password reset method), event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.
Built-ins: account.balance (available balance just before), txn.hour (Dhaka hour 0-23), txn.geo_is_home (bool: made in customer's home place), txn.amount_pct_of_monthly_avg (amount as whole % of avg monthly outgoing), counterparty.is_new (bool, payee never paid before), counterparty.first_seen_days (days since first paid this payee), counterparty.confirmed_fraud (bool, analysts confirmed payee as fraudster), counterparty.mins_since_beneficiary_add (minutes since customer added this payee as beneficiary).
Features. Window = "in the N minutes before this one". INC = this event also counts ("including this one"/"counting this one too"); otherwise earlier events only. OUT = outgoing payments (transfers, MFS cash-outs, card payments or bill payments). Use the keyword whose description fits; it is defined even if worded differently. Feature names are irregular: copy them from this list, never build a name by pattern.
f.out_count_10m / f.out_count_15m / f.out_count_20m / f.out_count_25m / f.out_count_30m: number of earlier OUT from same account in 10/15/20/25/30 min
f.out_cnt_60m: number of earlier OUT from same account in 60 min
f.out_sum_15m / f.out_sum_30m / f.out_sum_60m / f.out_sum_90m: total amount of earlier OUT from same account in N min
f.out_sum_30m_inc: total amount of OUT from same account in 30 min, INC
f.out_new_sum_90m: total amount of earlier transfers to never-paid-before payees from same account, 90 min
f.tr_max_60m: largest earlier transfer from same account, 60 min
f.mins_since_out: minutes since the account's latest earlier OUT
f.bills_20m: number of earlier bill payments from same account, 20 min
f.cashouts_10m: number of earlier MFS cash-outs from same ACCOUNT, 10 min
f.cash_count_60m: number of earlier MFS cash-outs by same CUSTOMER, 60 min
f.cash_max_45m: largest earlier MFS cash-out from same account, 45 min
f.agents_90m: number of different MFS agents among cash-outs from same account, 90 min, INC
f.card_cnt_5m: number of earlier card payments with same card, 5 min
f.card_count_10m: number of earlier card payments with same card, 10 min
f.card_txn_15m: number of earlier card payments with same card, 15 min
f.card_30m: number of earlier card payments with same card, 30 min
f.small_card_10m: number of earlier card payments of 100 Taka or less with same card, 10 min
f.card_max_30m: largest earlier card payment with same card, 30 min
f.card_max_120m: largest card payment with same card, 120 min, INC
f.senders_15m: number of different accounts that sent transfers to this same payee account, 15 min, INC
f.cp_senders_30m: number of different accounts that sent transfers to this same payee account, 30 min, INC
f.senders_to_cp_60m: number of different accounts that sent transfers to this same payee account, 60 min, INC
f.payers_60m: number of different accounts that sent EARLIER transfers to this same payee account, 60 min (not this one)
f.cust_amt_60m: total amount of earlier transfers or logins of same customer, 60 min
f.dev_big_60m: number of earlier transfers or MFS cash-outs of 10000 or more from same device, 60 min
f.dev_fail_30m: number of earlier failed logins on same DEVICE, 30 min
f.dev_people_60m: number of different customers among earlier logins or transfers on same device, 60 min
f.devices_60m: number of different devices among customer's earlier logins, 60 min
f.failed_25m: number of customer's earlier failed logins, 25 min
f.failed_logins_20m / f.failed_logins_30m / f.failed_logins_45m / f.failed_logins_60m: number of customer's earlier failed logins in 20/30/45/60 min (no other windows exist)
f.mins_since_fail: minutes since customer's latest failed login
f.mins_since_login: minutes since customer's latest successful login
f.mins_since_sim_swap: minutes since customer's latest SIM swap ("SIM was swapped 60 minutes ago or less" -> lte 60)
f.mins_since_device_change: minutes since customer's latest device change
f.mins_since_reset: minutes since customer's latest password reset
f.last_reset_method: method of customer's latest earlier password reset
f.new_device: new device of customer's latest device change
f.last_memo: memo of account's latest earlier transfer
f.last_out_memo: memo of account's latest earlier transfer or MFS cash-out

EXAMPLE
Text 1: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Text 2: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
{"rules":[{"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true},{"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}]}

MORE EXAMPLES
Text 1: "When the payee's bank is one of these: \"Dhaka Bank\", \"City Bank\", and it is not the case that either the payee was added as a beneficiary 30 minutes ago or less or the amount is less than 2000 Taka, decline it as mule activity, and keep checking the rest."
Text 2: "Approve it with no fraud reason and don't check any further rules if three things hold: the customer's segment is business, the previous transfer memo from this account is missing or null, and the number of different accounts that sent transfers to this payee in the 60 minutes before this one, this transfer included, is the string \"2\"."
Text 3: "If either the customer's credit score is less than 300 or both the customer's account was opened no more than 30 days ago and their age band is none of these: \"60+\", hold it for the analysts as a dormant reactivation and keep checking the rest."
Text 4: "Hold it as card testing and keep checking the rest if the card has been used for 5 or more card payments in the 10 minutes before this one and either the merchant sells something that contains any of these, ignoring case: \"gift\", \"Crypto\" or the merchant category is one of an empty list of values, which is never true."
{"rules":[{"when":{"all":[{"fact":"event.counterparty.bank","op":"in","value":["Dhaka Bank","City Bank"]},{"not":{"any":[{"fact":"counterparty.mins_since_beneficiary_add","op":"lte","value":30},{"fact":"event.amount","op":"lt","value":2000}]}}]},"decision":"DECLINE","reason":"MULE_ACTIVITY","freeze":false,"stop":false},{"when":{"all":[{"fact":"event.customer.segment","op":"eq","value":"BUSINESS"},{"fact":"f.last_memo","op":"is_missing","value":null},{"fact":"f.senders_to_cp_60m","op":"eq","value":"2"}]},"decision":"APPROVE","reason":"NONE","freeze":false,"stop":true},{"when":{"any":[{"fact":"undefined.credit_score","op":"lt","value":300},{"all":[{"fact":"event.customer.account_age_days","op":"lte","value":30},{"fact":"event.customer.age_band","op":"not_in","value":["60+"]}]}]},"decision":"HOLD","reason":"DORMANT_REACTIVATION","freeze":false,"stop":false},{"when":{"all":[{"fact":"f.card_count_10m","op":"gte","value":5},{"any":[{"fact":"event.merchant.category","op":"contains_any","value":["gift","Crypto"]},{"fact":"event.merchant.category","op":"in","value":[]}]}]},"decision":"HOLD","reason":"CARD_TESTING","freeze":false,"stop":false}]}
""".strip()


class CompileError(Exception):
    pass


class RateLimited(CompileError):
    pass


# ------------------------------------------------------------------ validation of model output
def _norm_cond(c, depth=0):
    if depth > 12 or not isinstance(c, dict):
        raise CompileError("bad condition")
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        if not isinstance(c[k], list):
            raise CompileError("bad group")
        return {k: [_norm_cond(x, depth + 1) for x in c[k]]}
    if "not" in c:
        return {"not": _norm_cond(c["not"], depth + 1)}
    if "fact" in c and "op" in c:
        fact, op = c["fact"], c["op"]
        if not isinstance(fact, str) or op not in OPS:
            raise CompileError(f"bad leaf {c}")
        val = c.get("value")
        if op in ("in", "not_in", "contains_any") and not isinstance(val, list):
            raise CompileError("list op needs array")
        if op in ("gt", "gte", "lt", "lte") and not (isinstance(val, (int, float)) and not isinstance(val, bool)):
            raise CompileError("numeric op needs number")
        if fact not in ALL_KEYWORDS and "event." + fact in ALL_KEYWORDS:
            fact = "event." + fact
        if fact not in ALL_KEYWORDS and "f." + fact in ALL_KEYWORDS:
            fact = "f." + fact
        if fact not in ALL_KEYWORDS and not fact.startswith("undefined."):
            alias = feature_alias(fact)
            if alias:
                log.warning("invented feature %s -> %s", fact, alias)
                fact = alias
            else:
                log.warning("unknown fact %s -> treated as missing", fact)
                fact = "undefined." + fact
        return {"fact": fact, "op": op, "value": val}
    raise CompileError(f"bad condition {c}")


# Feature families with irregular names: window (minutes) -> real keyword.
FAMILIES = [
    (("sender", "senders", "payer_count", "cp_send"), {15: "f.senders_15m", 30: "f.cp_senders_30m",
                                                     60: "f.senders_to_cp_60m"}),
    (("out_count", "out_cnt", "outgoing_count", "out_payments"), {10: "f.out_count_10m", 15: "f.out_count_15m",
                                                                  20: "f.out_count_20m", 25: "f.out_count_25m",
                                                                  30: "f.out_count_30m", 60: "f.out_cnt_60m"}),
    (("card_cnt", "card_count", "card_txn", "card_payments", "card_"), {5: "f.card_cnt_5m", 10: "f.card_count_10m",
                                                                        15: "f.card_txn_15m", 30: "f.card_30m"}),
    (("failed", "fail_login", "failed_login"), {20: "f.failed_logins_20m", 25: "f.failed_25m",
                                               30: "f.failed_logins_30m", 45: "f.failed_logins_45m",
                                               60: "f.failed_logins_60m"}),
]


def feature_alias(fact):
    """Map an invented f.<stem>_<N>m to the real feature of the same family and window, if any."""
    m = re.fullmatch(r"f\.([a-z_]+?)_(\d+)m", fact)
    if not m:
        return None
    stem, n = m.group(1), int(m.group(2))
    if any(w in stem for w in ("max", "sum", "amt", "small", "big", "dev", "inc", "new", "cash", "bill", "agent")):
        return None
    for keys, windows in FAMILIES:
        if any(k in stem + "_" for k in keys):
            return windows.get(n)
    return None


def normalize(obj):
    if not isinstance(obj, dict):
        raise CompileError("not object")
    then = obj.get("then") if isinstance(obj.get("then"), dict) else obj
    dec, reason = then.get("decision"), then.get("reason")
    if dec not in DECISIONS or reason not in REASONS:
        raise CompileError(f"bad outcome {dec} {reason}")
    freeze = then.get("freeze", False) is True and dec == "DECLINE"
    stop = obj.get("stop")
    if not isinstance(stop, bool):
        raise CompileError("stop missing")
    return {"when": _norm_cond(obj.get("when")), "decision": dec, "reason": reason,
            "freeze": freeze, "stop": stop}


def _extract_json(text):
    text = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    s, e = text.find("{"), text.rfind("}")
    if s < 0 or e < 0:
        raise CompileError("no json")
    return json.loads(text[s:e + 1])


# ------------------------------------------------------------------ model calls
_client = None


def client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=CALL_TIMEOUT)
    return _client


# $ per 1M tokens (input, output), Groq console Dec 2026
PRICES = {"openai/gpt-oss-120b": (0.33, 0.71), "openai/gpt-oss-20b": (0.17, 0.36), "qwen/qwen3.8-27b": (0.80, 4.00)}
MAX_SPEND = float(os.environ.get("MAX_SPEND", "2.4"))
SPENT = {"usd": 0.0, "calls": 0}


def _track_cost(mid, usage):
    pin, pout = PRICES.get(mid, (0.0, 0.0))
    SPENT["usd"] += (usage.get("prompt_tokens", 0) * pin + usage.get("completion_tokens", 0) * pout) / 1e6
    SPENT["calls"] += 1


def frugal():
    return SPENT["usd"] >= MAX_SPEND


# model -> monotonic time until which we skip it (after a 429)
_cooldown: dict[str, float] = {}


def _user_msg(texts):
    return "\n".join(f"Text {i + 1}: {json.dumps(t, ensure_ascii=False)}" for i, t in enumerate(texts))


async def _call_model(model, texts, effort=None):
    provider, mid = model.split(":", 1) if ":" in model and model.split(":", 1)[0] in ("groq", "openrouter") \
        else ("openrouter", model)
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": _user_msg(texts)}]
    if provider == "groq":
        url, key = GROQ_URL, os.environ.get("GROQ_API_KEY") or os.environ.get("GROK_API_KEY")
        body = {"model": mid, "temperature": 0, "max_completion_tokens": 1500 + 700 * len(texts),
                "messages": messages, "response_format": {"type": "json_object"}}
        if "gpt-oss" in mid:
            body.update(reasoning_effort=effort or REASONING_EFFORT, include_reasoning=False)
        elif "qwen" in mid:
            body.update(reasoning_format="hidden")
    else:
        url, key = OPENROUTER_URL, os.environ.get("OPENROUTER_API_KEY")
        body = {"model": mid, "temperature": 0, "max_tokens": 800 + 500 * len(texts), "messages": messages,
                "reasoning": {"enabled": False, "exclude": True}}
    if not key:
        raise CompileError(f"no key for {model}")
    t0 = time.time()
    r = await client().post(url, json=body, headers={"Authorization": f"Bearer {key}"})
    if r.status_code == 429:
        retry = 20.0
        m = re.search(r"try again in ([\d.]+)s", r.text)
        if m:
            retry = float(m.group(1))
        raise RateLimited(f"429 retry in {retry}s", retry)
    if r.status_code >= 400:
        raise CompileError(f"HTTP {r.status_code}: {r.text[:200]}")
    js = r.json()
    _track_cost(mid, js.get("usage") or {})
    msg = js["choices"][0]["message"]
    data = _extract_json(msg.get("content") or "")
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, list) and len(texts) == 1 and isinstance(data, dict) and "when" in data:
        rules = [data]
    if not isinstance(rules, list) or len(rules) != len(texts):
        raise CompileError("wrong number of rules")
    out = []
    for r_ in rules:
        try:
            out.append(normalize(r_))
        except CompileError as ex:
            log.warning("%s produced invalid rule: %r", model, ex)
            out.append(None)
    log.info("compiled %d text(s) with %s in %.2fs", len(texts), model, time.time() - t0)
    return out


VOTES = int(os.environ.get("VOTES", "3"))
VOTE_GRACE = float(os.environ.get("VOTE_GRACE", "3.0"))


def canon(c):
    """Canonical condition: flatten all-in-all / any-in-any, collapse single-child groups."""
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        kids = []
        for x in c[k]:
            x = canon(x)
            if k in x:
                kids.extend(x[k])
            else:
                kids.append(x)
        if len(kids) == 1:
            return kids[0]
        return {k: kids}
    if "not" in c:
        return {"not": canon(c["not"])}
    return c


_MASK = re.compile(r'"[^"]*"|“[^”]*”')
_REASON_WORDS = [
    ("ACCOUNT_TAKEOVER", r"as an? account takeover"),
    ("MULE_ACTIVITY", r"as (?:a )?mule activity"),
    ("SOCIAL_ENGINEERING_SCAM", r"as an? social engineering scam"),
    ("CARD_TESTING", r"as (?:a )?card testing"),
    ("DORMANT_REACTIVATION", r"as an? dormant reactivation"),
    ("NONE", r"with no fraud reason"),
]


def outcome_from_text(text):
    """The outcome wording is fixed by the spec (Rule Language §1.7), so read it deterministically.
    Returns dict of the parts found unambiguously."""
    t = _MASK.sub('""', text).lower().replace("’", "'")
    out = {}
    decs = set(re.findall(r"\b(approve|hold|decline)\s+it\b", t))
    if len(decs) == 1:
        out["decision"] = decs.pop().upper()
    reasons = {code for code, pat in _REASON_WORDS if re.search(pat, t)}
    if len(reasons) == 1:
        out["reason"] = reasons.pop()
    stop_t = bool(re.search(r"(?:don't|do not|never) check any further rules", t))
    stop_f = bool(re.search(r"keep checking the rest", t))
    if stop_t != stop_f:
        out["stop"] = stop_t
    out["freeze"] = bool(re.search(r"freez(?:e|ing) the account", t))
    return out


def finalize(rule, text):
    rule = dict(rule, when=canon(rule["when"]))
    det = outcome_from_text(text)
    for k, v in det.items():
        if rule.get(k) != v:
            log.info("outcome %s overridden from text: %r -> %r", k, rule.get(k), v)
            rule[k] = v
    if rule["decision"] != "DECLINE":
        rule["freeze"] = False
    return rule


ESCALATE_VOTES = int(os.environ.get("ESCALATE_VOTES", "2"))
ESCALATE_EFFORT = os.environ.get("ESCALATE_EFFORT", "low")


async def _vote(model, texts):
    """VOTES parallel calls; if any text's votes disagree, ESCALATE_VOTES more at higher effort.
    Majority per text on the canonical rule."""
    n = 1 if frugal() else VOTES
    results = await _gather_votes(model, texts, [None] * n)
    split = any(len({json.dumps(finalize(r[i], t), sort_keys=True) for r in results if r[i] is not None}) > 1
                for i, t in enumerate(texts))
    missing = any(all(r[i] is None for r in results) for i in range(len(texts)))
    if (split or missing) and not frugal() and ESCALATE_VOTES > 0:
        log.warning("escalating %d text(s): votes split=%s missing=%s", len(texts), split, missing)
        results += await _gather_votes(model, texts, [ESCALATE_EFFORT] * ESCALATE_VOTES, grace=2.0)
    return _majority(texts, results)


async def _gather_votes(model, texts, efforts, grace=None):
    tasks = [asyncio.ensure_future(_call_model(model, texts, e)) for e in efforts]
    grace = VOTE_GRACE if grace is None else grace
    done_results = []
    first_at = None
    pending = set(tasks)
    while pending:
        timeout = None if first_at is None else max(0.0, first_at + grace - time.monotonic())
        done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break
        for t in done:
            try:
                done_results.append(t.result())
                if first_at is None:
                    first_at = time.monotonic()
            except Exception as ex:
                if isinstance(ex, RateLimited):
                    _cooldown[model] = time.monotonic() + min(ex.args[1], 60)
                log.warning("%s vote call failed: %r", model, ex)
    for t in pending:
        t.cancel()
    return done_results


def _majority(texts, done_results):
    out = []
    for i, text in enumerate(texts):
        cands = [finalize(res[i], text) for res in done_results if res[i] is not None]
        if not cands:
            out.append(None)
            continue
        counts = {}
        for c in cands:
            k = json.dumps(c, sort_keys=True)
            counts.setdefault(k, [0, c])[0] += 1
        best = max(counts.values(), key=lambda v: v[0])
        if len(counts) > 1:
            log.warning("vote split %s for text %r", [v[0] for v in counts.values()], text[:60])
        out.append(best[1])
    return out


async def _compile_batch(texts):
    """Returns list aligned with texts: rule dict or None. Primary model votes; others fall through."""
    result = [None] * len(texts)
    todo = list(range(len(texts)))
    if VOTES > 1 and MODELS and _cooldown.get(MODELS[0], 0) <= time.monotonic():
        got = await _vote(MODELS[0], texts)
        todo = []
        for i, rule in enumerate(got):
            if rule is None:
                todo.append(i)
            else:
                result[i] = rule
    for model in MODELS[1:] if VOTES > 1 else MODELS:
        if not todo:
            break
        if _cooldown.get(model, 0) > time.monotonic():
            continue
        try:
            got = await _call_model(model, [texts[i] for i in todo])
        except RateLimited as ex:
            _cooldown[model] = time.monotonic() + min(ex.args[1], 60)
            log.warning("%s rate limited (%s)", model, ex.args[0])
            continue
        except Exception as ex:
            log.warning("%s failed: %r", model, ex)
            continue
        still = []
        for i, rule in zip(todo, got):
            if rule is None:
                still.append(i)
            else:
                result[i] = finalize(rule, texts[i])
        todo = still
    return result


# ------------------------------------------------------------------ cache + public API
_cache: dict[str, dict] = {}
_inflight: dict[str, asyncio.Future] = {}


def load_cache():
    try:
        with open(CACHE_FILE) as f:
            _cache.update(json.load(f))
        log.info("loaded %d cached rules", len(_cache))
    except Exception:
        pass


def _save_cache():
    try:
        with open(CACHE_FILE, "w") as f:
            json.dump(_cache, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


async def compile_texts(texts):
    """Compile many texts with one model request for all uncached ones. Returns {text: rule|None}."""
    loop = asyncio.get_running_loop()
    mine = []
    for t in dict.fromkeys(texts):
        if t not in _cache and t not in _inflight:
            _inflight[t] = loop.create_future()
            mine.append(t)
    if mine:
        try:
            rules = await _compile_batch(mine)
        except Exception:
            log.exception("batch compile crashed")
            rules = [None] * len(mine)
        for t, r in zip(mine, rules):
            if r is not None:
                _cache[t] = r
            fut = _inflight.pop(t)
            fut.set_result(r)
        if any(r is not None for r in rules):
            _save_cache()
    out = {}
    for t in texts:
        if t in _cache:
            out[t] = _cache[t]
        elif t in _inflight:
            out[t] = await asyncio.shield(_inflight[t])
        else:
            out[t] = None  # failed in this attempt
    return out


async def compile_text(text):
    r = (await compile_texts([text]))[text]
    if r is None:
        raise CompileError("compile failed")
    return r

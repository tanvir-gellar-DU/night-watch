"""Compile spoken English rule texts into exact rules via an LLM (OpenRouter)."""
import asyncio
import json
import logging
import os
import re
import time

import httpx

from .keywords import ALL_KEYWORDS

log = logging.getLogger("compiler")

API_URL = "https://openrouter.ai/api/v1/chat/completions"
MODELS = [m.strip() for m in os.environ.get(
    "OPENROUTER_MODELS", "anthropic/claude-opus-5.5,anthropic/claude-sonnet-5.5").split(",") if m.strip()]
# After the first valid answer arrives, wait at most this long for a more preferred model.
PREFER_GRACE = float(os.environ.get("PREFER_GRACE", "2.5"))
CALL_TIMEOUT = float(os.environ.get("CALL_TIMEOUT", "25"))
CACHE_FILE = os.environ.get("COMPILE_CACHE", os.path.join(os.path.dirname(__file__), "..", "compile_cache.json"))

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

SYSTEM_PROMPT = r"""
You compile a bank risk desk's spoken English fraud rule into an exact JSON rule. Output ONLY one JSON object, no prose.

OUTPUT FORMAT
{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false, "stop": true|false}
condition := {"fact": <keyword>, "op": <op>, "value": <json value>}
           | {"all": [condition, ...]} | {"any": [condition, ...]} | {"not": condition}
op := eq | neq | gt | gte | lt | lte | in | not_in | contains_any | is_missing
reason := ACCOUNT_TAKEOVER ("as an account takeover") | MULE_ACTIVITY ("as mule activity") |
          SOCIAL_ENGINEERING_SCAM ("as a social engineering scam") | CARD_TESTING ("as card testing") |
          DORMANT_REACTIVATION ("as a dormant reactivation") | NONE ("with no fraud reason")
decision words: "approve it" -> APPROVE, "hold it (for the analysts)" -> HOLD, "decline it" -> DECLINE.
freeze: true only if it says "freeze the account"; otherwise false.
stop: "don't check any further rules" -> true; "keep checking the rest" -> false.

HOW THE DESK SPEAKS (strict conventions, follow exactly)
- Boundaries: "X or more"/"at least X" -> gte; "X or less"/"no more than X" -> lte; "more than X" -> gt; "less than X" -> lt.
- "is not equal to"/"is something other than" -> neq. "it is not the case that ..." -> {"not": ...} over exactly the group it covers. "is missing or null" -> is_missing (value null).
- "is one of ..." -> in (array, every element in order). "is none of ..." -> not_in (array, even for one element). "contains any of these, ignoring case: ..." -> contains_any (array of strings, copy each exactly as quoted).
- Empty list said explicitly: "one of an empty list of values, which is never true" -> {"op":"in","value":[]}; "none of an empty list" -> not_in []; "contains any of an empty list" -> contains_any []. "all of an empty list of conditions are met, which is always true" -> {"all": []}; "any one of an empty list of conditions" -> {"any": []}.
- Grouping: "both A and B" -> all; "either A or B" -> any; "all of these: ..." -> all; "any one of these: ..." -> any; "N things: ..." / "when three things come together" -> all. Top-level conditions joined by "and" -> all. Keep the nesting exactly as spoken. A rule with a single condition may be that leaf alone.
- Numbers are digits; copy exactly (may be negative or huge). Quoted strings are copied EXACTLY (case, spaces, Bangla) without the quotes.
- Types: booleans -> true/false; "null" -> null. If the type is named, use it: "the number 1" -> 1 (number), "the string \"7000\"" -> "7000" (string), "the string \"true\"" -> "true". Never coerce types yourself.
- Published enums may be said in plain words: rails NPSB, BEFTN, RTGS, INTERNAL ("sent by RTGS" -> event.rail eq "RTGS"); segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL ("elderly customers" -> event.customer.segment eq "ELDERLY"; "expat family" -> "EXPAT_FAMILY"); age bands "18-25","26-35","36-45","46-59","60+" ("aged 60 or more" -> event.customer.age_band eq "60+", "aged 26 to 35" -> "26-35"); entry modes ONLINE, POS ("at a point of sale"/"in person" -> "POS"); verdicts FRAUD, LEGIT; event types TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, ANALYST_VERDICT.
- Nothing extra: encode every part of the condition that is said, and nothing else. Do not add checks of your own. The text decides, even if it looks like a mistake.
- "a transfer to a payee they have never paid before" / "a new payee" -> {"fact":"counterparty.is_new","op":"eq","value":true} (do NOT add an event.type check for it). Only add event.type when the text explicitly restricts the kind of event by itself (e.g. "if this is an MFS cash-out", "for card payments").
- "Outgoing payments" are always said with their four kinds (transfers, MFS cash-outs, card payments or bill payments).
- If the text mentions something NOT defined in the keyword table below (e.g. a risk score, a feature over a window that is not listed, e.g. failed logins in 15 minutes), use a fact name starting with "undefined." (e.g. "undefined.risk_score", "undefined.failed_logins_15m") and still encode the comparison as spoken. Never substitute a near match with a different window or a different meaning.

KEYWORD TABLE (use these exact keywords)
Event fields (read from the current event):
event.type; event.amount (amount in Taka); event.account_id (customer's own account); event.customer.id; event.customer.segment; event.customer.age_band; event.customer.account_age_days (days since account opened); event.customer.last_active_days (days since last active before tonight); event.customer.avg_monthly_out (average monthly outgoing amount); event.customer.home_geo (usual city/district); event.geo (where this event was made); event.device_id (device used); event.rail; event.memo (free text the customer wrote); event.counterparty.account_id (payee's account); event.counterparty.bank (payee's bank); event.counterparty.name (payee's name); event.counterparty.first_seen (date first paid this payee); event.agent_id (MFS agent); event.card_id; event.merchant.id; event.merchant.category (what the merchant sells); event.merchant.country; event.entry_mode; event.biller_category (kind of bill); event.source (who paid the salary); event.source_country (where the remittance came from); event.success (whether login worked); event.old_device_id; event.new_device_id; event.method (how password was reset); event.beneficiary.account_id; event.beneficiary.bank; event.beneficiary.name; event.ref_seq; event.verdict.

Built-in facts:
account.balance = what the customer could still spend from the account just before this event (available balance).
txn.hour = hour on a Dhaka clock when the event happened, 0-23.
txn.geo_is_home = (boolean) the event's place is exactly the customer's usual city/home.
txn.amount_pct_of_monthly_avg = amount as a whole percentage of the customer's average monthly outgoing amount.
counterparty.is_new = (boolean) transfer to a payee this customer has never paid before.
counterparty.first_seen_days = how many days ago (Dhaka calendar) the customer first paid this payee.
counterparty.confirmed_fraud = (boolean) the analysts have confirmed this payee as a fraudster.
counterparty.mins_since_beneficiary_add = full minutes since this customer last added this payee as a beneficiary.

Features ("before this event" = in the N minutes before it, both ends included; "current also counts" means the wording includes this event, e.g. "including this one"; otherwise only earlier events count). "Outgoing payments" = transfers, MFS cash-outs, card payments or bill payments.
f.agents_90m = number of different MFS agents among MFS cash-outs from the same account in the 90 minutes before, INCLUDING this one.
f.bills_20m = number of earlier bill payments from the same account in the 20 minutes before.
f.card_30m = number of earlier card payments with the same card in the 30 minutes before.
f.card_cnt_5m = number of earlier card payments with the same card in the 5 minutes before.
f.card_count_10m = number of earlier card payments with the same card in the 10 minutes before.
f.card_txn_15m = number of earlier card payments with the same card in the 15 minutes before.
f.card_max_120m = largest amount among card payments with the same card in the 120 minutes before, INCLUDING this one.
f.card_max_30m = largest amount among earlier card payments with the same card in the 30 minutes before (not this one).
f.small_card_10m = number of earlier card payments with the same card of at most 100 Taka in the 10 minutes before.
f.cash_count_60m = number of earlier MFS cash-outs by the same CUSTOMER in the 60 minutes before.
f.cash_max_45m = largest amount among earlier MFS cash-outs from the same account in the 45 minutes before.
f.cashouts_10m = number of earlier MFS cash-outs from the same ACCOUNT in the 10 minutes before.
f.cp_senders_30m = number of different sending accounts among transfers to the same payee account in the 30 minutes before, INCLUDING this one.
f.senders_15m = number of different sending accounts among transfers to the same payee account in the 15 minutes before, INCLUDING this one.
f.senders_to_cp_60m = number of different sending accounts among transfers to the same payee account in the 60 minutes before, INCLUDING this one.
f.payers_60m = number of different sending accounts among EARLIER transfers to the same payee account in the 60 minutes before (NOT including this one).
f.cust_amt_60m = sum of amounts over earlier transfers or logins of the same customer in the 60 minutes before.
f.dev_big_60m = number of earlier transfers or MFS cash-outs from the same device of at least 10000 Taka in the 60 minutes before.
f.dev_fail_30m = number of earlier failed logins on the same DEVICE in the 30 minutes before.
f.dev_people_60m = number of different customers among earlier logins or transfers on the same device in the 60 minutes before.
f.devices_60m = number of different devices among earlier logins of the same customer in the 60 minutes before.
f.failed_25m = number of earlier failed logins of the same customer in the 25 minutes before.
f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m = number of earlier failed logins of the same customer in the 20/30/45/60 minutes before. (No other windows exist.)
f.last_memo = memo of the latest earlier transfer from the same account.
f.last_out_memo = memo of the latest earlier transfer or MFS cash-out from the same account.
f.last_reset_method = method of the customer's latest earlier password reset.
f.mins_since_device_change = minutes since the customer's latest device change.
f.mins_since_fail = minutes since the customer's latest failed login.
f.mins_since_login = minutes since the customer's latest successful login.
f.mins_since_out = minutes since the account's latest outgoing payment.
f.mins_since_reset = minutes since the customer's latest password reset.
f.mins_since_sim_swap = minutes since the customer's latest SIM swap ("SIM was swapped 60 minutes ago or less" -> lte 60).
f.new_device = the new device of the customer's latest device change.
f.out_cnt_60m = number of earlier outgoing payments from the same account in the 60 minutes before.
f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m = number of earlier outgoing payments from the same account in the 10/15/20/25/30 minutes before. (60 is f.out_cnt_60m; no other windows.)
f.out_new_sum_90m = sum of amounts of earlier transfers from the same account to payees never paid before, in the 90 minutes before.
f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m = sum of amounts of earlier outgoing payments from the same account in the 15/30/60/90 minutes before (not this one).
f.out_sum_30m_inc = sum of amounts of outgoing payments from the same account in the 30 minutes before, INCLUDING this one.
f.tr_max_60m = largest amount among earlier transfers from the same account in the 60 minutes before.

EXAMPLE
Text: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Output: {"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}

Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}
""".strip()


class CompileError(Exception):
    pass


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
        if fact not in ALL_KEYWORDS and not fact.startswith("undefined."):
            log.warning("unknown fact %s -> treated as missing", fact)
        return {"fact": fact, "op": op, "value": val}
    raise CompileError(f"bad condition {c}")


def normalize(obj):
    if not isinstance(obj, dict):
        raise CompileError("not object")
    then = obj.get("then") if isinstance(obj.get("then"), dict) else obj
    dec, reason = then.get("decision"), then.get("reason")
    if dec not in DECISIONS or reason not in REASONS:
        raise CompileError(f"bad outcome {dec} {reason}")
    freeze = bool(then.get("freeze", False)) and dec == "DECLINE"
    stop = obj.get("stop")
    if not isinstance(stop, bool):
        raise CompileError("stop missing")
    return {"when": _norm_cond(obj.get("when")), "decision": dec, "reason": reason,
            "freeze": freeze, "stop": stop}


def _extract_json(text):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    s, e = text.find("{"), text.rfind("}")
    if s < 0 or e < 0:
        raise CompileError("no json")
    return json.loads(text[s:e + 1])


_client: httpx.AsyncClient | None = None


def client():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=CALL_TIMEOUT)
    return _client


async def _call_model(model, text):
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise CompileError("OPENROUTER_API_KEY not set")
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1500,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Text: {json.dumps(text, ensure_ascii=False)}\nOutput:"},
        ],
    }
    t0 = time.time()
    r = await client().post(API_URL, json=body, headers={"Authorization": f"Bearer {key}"})
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    rule = normalize(_extract_json(content))
    log.info("compiled with %s in %.2fs", model, time.time() - t0)
    return rule


async def _compile_text_uncached(text):
    """Race the models; prefer earlier models in MODELS, but don't wait long once one answer is in."""
    tasks = {asyncio.create_task(_call_model(m, text)): i for i, m in enumerate(MODELS)}
    results = {}
    first_ok_at = None
    pending = set(tasks)
    while pending:
        timeout = None
        if first_ok_at is not None:
            timeout = max(0.0, first_ok_at + PREFER_GRACE - time.time())
        done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break
        for t in done:
            try:
                results[tasks[t]] = t.result()
                if first_ok_at is None:
                    first_ok_at = time.time()
            except Exception as ex:  # noqa
                log.warning("model %s failed: %r", MODELS[tasks[t]], ex)
        if 0 in results:
            break
    for t in pending:
        t.cancel()
    if not results:
        raise CompileError("all models failed")
    return results[min(results)]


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


async def compile_text(text):
    if text in _cache:
        return _cache[text]
    if text in _inflight:
        return await asyncio.shield(_inflight[text])
    fut = asyncio.get_running_loop().create_future()
    _inflight[text] = fut
    try:
        rule = None
        for attempt in range(2):
            try:
                rule = await _compile_text_uncached(text)
                break
            except Exception as ex:
                log.warning("compile attempt %d failed: %r", attempt, ex)
        if rule is None:
            raise CompileError("compile failed")
        _cache[text] = rule
        _save_cache()
        fut.set_result(rule)
        return rule
    except Exception as ex:
        fut.set_exception(ex)
        fut.exception()  # mark retrieved
        raise
    finally:
        _inflight.pop(text, None)


async def compile_rule(rule):
    """rule: {id, priority, enabled, text}. Returns compiled dict or None on failure."""
    try:
        c = await compile_text(rule.get("text", ""))
    except Exception as ex:
        log.error("rule %s failed to compile: %r", rule.get("id"), ex)
        return None
    return dict(c, id=rule["id"], priority=rule.get("priority", 0))

"""Compile tricky rule texts with the live LLM and compare with hand-written expected rules.

usage: (with OPENROUTER_API_KEY set) python -m tests.compile_cases
"""
import asyncio
import json
import os
import sys
import time

os.environ.setdefault("COMPILE_CACHE", "/dev/null")
from app import compiler  # noqa: E402

L = lambda f, op, v=None: {"fact": f, "op": op, "value": v}  # noqa: E731

CASES = [
    ("If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules.",
     {"when": {"all": [L("f.mins_since_sim_swap", "lte", 60), L("counterparty.is_new", "eq", True),
                       {"any": [L("event.amount", "gte", 50000), L("f.out_count_10m", "gte", 1)]}]},
      "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True}),
    ("Hold it for the analysts as mule activity, and keep checking the rest, when 3 or more different accounts have sent transfers to this same payee account in the 15 minutes before this one, counting this transfer too.",
     {"when": L("f.senders_15m", "gte", 3), "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("If the memo contains any of these, ignoring case: \"lottery\", \"পুরস্কার\", \"Prize\", and the customer is elderly, decline it as a social engineering scam and don't check any further rules.",
     {"when": {"all": [L("event.memo", "contains_any", ["lottery", "পুরস্কার", "Prize"]), L("event.customer.segment", "eq", "ELDERLY")]},
      "decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": True}),
    ("When it is not the case that both the merchant's country is \"BD\" and the card was used at a point of sale, and the same card already made 3 or more card payments of 100 Taka or less in the 10 minutes before this one, decline it as card testing, freeze the account and don't check any further rules.",
     {"when": {"all": [{"not": {"all": [L("event.merchant.country", "eq", "BD"), L("event.entry_mode", "eq", "POS")]}},
                       L("f.small_card_10m", "gte", 3)]},
      "decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True, "stop": True}),
    ("If the customer's risk score is more than 80, hold it as an account takeover and keep checking the rest.",
     {"when": L("undefined.*", "gt", 80), "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}),
    ("Approve it with no fraud reason and don't check any further rules if the transfer is sent by RTGS and whether the payee is new equals the number 1.",
     {"when": {"all": [L("event.rail", "eq", "RTGS"), L("counterparty.is_new", "eq", 1)]},
      "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": True}),
    ("If the customer was last active 365 days ago or more and the amount is at least 90 percent of their average monthly outgoing amount, hold it for the analysts as a dormant reactivation and keep checking the rest.",
     {"when": {"all": [L("event.customer.last_active_days", "gte", 365), L("txn.amount_pct_of_monthly_avg", "gte", 90)]},
      "decision": "HOLD", "reason": "DORMANT_REACTIVATION", "freeze": False, "stop": False}),
    ("Decline it as an account takeover and keep checking the rest when the customer's latest password reset was done by a method that is none of these: \"SMS_OTP\", and the memo is missing or null.",
     {"when": {"all": [L("f.last_reset_method", "not_in", ["SMS_OTP"]), L("event.memo", "is_missing")]},
      "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}),
    ("If the customer failed to log in 3 or more times in the 15 minutes before this event, decline it as an account takeover and don't check any further rules.",
     {"when": L("undefined.*", "gte", 3), "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": True}),
    ("Hold it as mule activity and keep checking the rest if any one of these is true: the agent has paid cash-outs from this account to 3 or more different agents in the 90 minutes before this one, including this one; the amount of the biggest earlier MFS cash-out from this account in the 45 minutes before this one is more than 20000; or the customer's segment is one of an empty list of values, which is never true.",
     {"when": {"any": [L("f.agents_90m", "gte", 3), L("f.cash_max_45m", "gt", 20000), L("event.customer.segment", "in", [])]},
      "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}),
    ("If the amount is the string \"7000\", approve it with no fraud reason and keep checking the rest.",
     {"when": L("event.amount", "eq", "7000"), "decision": "APPROVE", "reason": "NONE", "freeze": False, "stop": False}),
    ("If it happened at hour 1 or later by the Dhaka clock and the hour is less than 5, and the place it was made is not the customer's home, and the customer is aged 60 or more, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     {"when": {"all": [L("txn.hour", "gte", 1), L("txn.hour", "lt", 5), L("txn.geo_is_home", "eq", False), L("event.customer.age_band", "eq", "60+")]},
      "decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False, "stop": False}),
]


def same(got, exp):
    if isinstance(exp, dict) and isinstance(got, dict):
        if exp.get("fact") == "undefined.*":
            return str(got.get("fact", "")).startswith("undefined.") and got.get("op") == exp["op"] and got.get("value") == exp["value"]
        if set(exp) != set(got):
            return False
        return all(same(got[k], exp[k]) for k in exp)
    if isinstance(exp, list) and isinstance(got, list):
        return len(exp) == len(got) and all(same(g, e) for g, e in zip(got, exp))
    return type(got) is type(exp) and got == exp


def flat(c):
    """Single-element all/any collapse for comparison."""
    if isinstance(c, dict):
        for k in ("all", "any"):
            if k in c:
                kids = [flat(x) for x in c[k]]
                return kids[0] if len(kids) == 1 else {k: kids}
        if "not" in c:
            return {"not": flat(c["not"])}
    return c


BATCH = int(os.environ.get("BATCH", "4"))


async def main():
    models = sys.argv[1:] or [None]
    for m in models:
        if m:
            compiler.MODELS[:] = [m]
        print(f"=== models: {compiler.MODELS}")
        t0 = time.time()
        texts = [t for t, _ in CASES]
        res = []
        for i in range(0, len(texts), BATCH):
            res += await compiler._compile_batch(texts[i:i + BATCH])
        ok = 0
        for (t, exp), got in zip(CASES, res):
            if got is None:
                print("ERR ", t[:70])
                continue
            g = dict(got, when=flat(got["when"]))
            if same(g, exp):
                ok += 1
            else:
                print("DIFF", t[:90])
                print("   got:", json.dumps(g, ensure_ascii=False))
                print("  want:", json.dumps(exp, ensure_ascii=False))
        print(f"{ok}/{len(CASES)} correct in {time.time() - t0:.1f}s\n")


if __name__ == "__main__":
    asyncio.run(main())

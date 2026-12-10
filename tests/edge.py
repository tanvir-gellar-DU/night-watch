"""Edge-case scenarios against the in-process app (rules pre-seeded, no LLM)."""
import asyncio
import json
import time

import httpx

from app import compiler, main

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")

RULE_HOLD_BIG = "HOLD-BIG"
RULE_DECLINE_FRAUD = "DECLINE-FRAUD-PAYEE"
compiler._cache[RULE_HOLD_BIG] = {"when": {"fact": "event.amount", "op": "gte", "value": 50000},
                                  "decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}
compiler._cache[RULE_DECLINE_FRAUD] = {"when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                                       "decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": True,
                                       "stop": True}
RULES = {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
    {"id": "R1", "priority": 5, "enabled": True, "text": RULE_DECLINE_FRAUD},
    {"id": "R2", "priority": 10, "enabled": True, "text": RULE_HOLD_BIG},
]}

fails = 0


def check(name, cond, info=""):
    global fails
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  -> {info}"))
    if not cond:
        fails += 1


def ts(m):
    h, mm = divmod(m, 60)
    return f"2026-12-10T{22 + h:02d}:{mm:02d}:00+06:00"


def ev(sid, seq, typ, minute, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": ts(minute), "received_at": ts(minute)}
    e.update(kw)
    return e


def start(sid, accounts, cap=5):
    return ev(sid, 1, "SESSION_START", 0, config={
        "night_start": ts(0), "night_end": ts(100), "hold_capacity_per_hour": cap, "gap_timeout_ms": 1500,
        "accounts": accounts, "rules": RULES})


def transfer(sid, seq, minute, amount, acct="A-1", cp="X-9", rail="NPSB", cust=CUST):
    return ev(sid, seq, "TRANSFER", minute, customer=cust, account_id=acct, amount=amount, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": None})


async def main_():
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t", timeout=20)

    async def post(e):
        r = await c.post("/decide", content=json.dumps(e) if not isinstance(e, str) else e)
        return r.status_code, r.json()

    # ---- validation
    st, b = await post("{bad")
    check("malformed json", (st, b) == (400, {"error": "MALFORMED_JSON"}), b)
    st, b = await post(ev("NOPE", 2, "LOGIN", 1, customer=CUST, device_id="D", geo="G", success=True))
    check("unknown session", b == {"error": "UNKNOWN_SESSION"}, b)
    st, b = await post(ev("S1", 2, "WHAT", 1))
    check("unknown type", b == {"error": "UNKNOWN_TYPE"}, b)

    accs = [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
            {"account_id": "A-2", "customer_id": "C-2", "balance": 0}]
    st, b = await post(start("S1", accs))
    check("start ack", st == 200 and b["decision"] == "ACK", b)

    bad = transfer("S1", 2, 1, 0)
    st, b = await post(bad)
    check("non-positive amount", b == {"error": "INVALID_FIELD"}, b)
    bad = transfer("S1", 2, 1, 100); del bad["rail"]
    st, b = await post(bad)
    check("missing rail", b == {"error": "MISSING_FIELD"}, b)
    st, b = await post(transfer("S1", 2, 1, 100, acct="A-404"))
    check("unknown account", b == {"error": "UNKNOWN_ACCOUNT"}, b)
    st, b = await post(transfer("S1", 2, 1, 100, cp="A-404", rail="INTERNAL"))
    check("unknown internal cp", b == {"error": "UNKNOWN_ACCOUNT"}, b)

    # ---- normal + internal + duplicate
    e2 = transfer("S1", 2, 1, 1000, cp="A-2", rail="INTERNAL")
    st, b = await post(e2)
    check("internal approve", b["decision"] == "APPROVE" and b["balance_after"] == 99000, b)
    st, b2 = await post(e2)
    check("duplicate same", b2 == b, b2)
    e2x = dict(e2, amount=5)
    st, b3 = await post(e2x)
    check("payload mismatch", (st, b3) == (409, {"error": "PAYLOAD_MISMATCH"}), b3)

    # ---- hold, verdict LEGIT on internal-like payee, FRAUD marks payee
    st, b = await post(transfer("S1", 3, 2, 60000, cp="X-BAD"))
    check("hold big", b["decision"] == "HOLD" and b["balance_after"] == 39000 and b["matched_rules"] == ["R2"], b)
    check("facts", b["facts"] == {"counterparty.confirmed_fraud": False}, b.get("facts"))
    st, b = await post(ev("S1", 4, "ANALYST_VERDICT", 3, ref_seq=3, verdict="FRAUD"))
    check("verdict ack", b["decision"] == "ACK", b)
    st, b = await post(transfer("S1", 5, 4, 100, cp="X-BAD"))
    check("fraud released + decline/freeze", b["decision"] == "DECLINE" and b["balance_after"] == 99000
          and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
          and b["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"], b)
    st, b = await post(transfer("S1", 6, 5, 100))
    check("frozen", b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == [], b)
    st, b = await post(ev("S1", 7, "SALARY_CREDIT", 6, customer=CUST, account_id="A-1", amount=500, source="X"))
    check("credit into frozen", b["decision"] == "APPROVE" and b["balance_after"] == 99500, b)

    # ---- out of order + gap + stale
    t0 = time.time()
    r9 = asyncio.create_task(post(ev("S1", 9, "SESSION_END", 9)))
    await asyncio.sleep(0.05)
    st, b = await r9
    el = time.time() - t0
    check(f"gap given up after ~2.5s ({el:.2f}s)", 2.4 < el < 3.5 and b["decision"] == "ACK", b)
    st, b = await post(ev("S1", 8, "SIM_SWAP", 8, customer=CUST))
    check("late copy stale", (st, b) == (409, {"error": "STALE_SEQ"}), b)

    # ---- rush: 30 concurrent withdrawals, out of order
    accs = [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}]
    await post(start("S2", accs, cap=0))
    evs = [transfer("S2", s, 1, 10000) for s in range(2, 32)]
    import random
    random.shuffle(evs)
    res = await asyncio.gather(*(post(e) for e in evs))
    by = {e["seq"]: b for e, (st, b) in zip(evs, res)}
    appr = [s for s in sorted(by) if by[s]["decision"] == "APPROVE"]
    check("rush: first 10 approved", appr == list(range(2, 12)), appr)
    check("rush: final balance 0", by[31]["balance_after"] == 0 and by[31]["reason_codes"] == ["INSUFFICIENT_FUNDS"],
          by[31])

    # ---- hold capacity 0 -> APPROVE w/ HOLD_CAPACITY_EXCEEDED
    accs = [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}]
    await post(start("S3", accs, cap=1))
    st, b = await post(transfer("S3", 2, 1, 50000))
    check("hold uses capacity", b["decision"] == "HOLD", b)
    st, b = await post(transfer("S3", 3, 2, 50000))
    check("capacity exceeded", b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
          and b["matched_rules"] == ["R2"] and b["balance_after"] == 0, b)

    print(f"\n{fails} failures")
    await c.aclose()


asyncio.run(main_())


async def clarifications():
    """Organizer clarifications: winning-decision reasons only; received_at may differ on duplicates."""
    compiler._cache["T-HOLD-ATO"] = {"when": {"fact": "event.amount", "op": "gte", "value": 10},
                                     "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False}
    compiler._cache["T-DECL-MULE"] = {"when": {"fact": "event.amount", "op": "gte", "value": 10},
                                      "decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False, "stop": False}
    compiler._cache["T-DECL-SCAM"] = {"when": {"fact": "event.amount", "op": "gte", "value": 10},
                                      "decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False,
                                      "stop": False}
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t", timeout=20)
    rules = {"version": "C", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        {"id": "A", "priority": 1, "enabled": True, "text": "T-HOLD-ATO"},
        {"id": "B", "priority": 2, "enabled": True, "text": "T-DECL-MULE"},
        {"id": "C", "priority": 3, "enabled": True, "text": "T-DECL-SCAM"}]}
    st = ev("CL", 1, "SESSION_START", 0, config={
        "night_start": ts(0), "night_end": ts(100), "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000}], "rules": rules})
    await c.post("/decide", content=json.dumps(st))
    e = transfer("CL", 2, 1, 100)
    b = (await c.post("/decide", content=json.dumps(e))).json()
    check("strictest decision", b["decision"] == "DECLINE", b)
    check("reasons only from winning-decision rules", b["reason_codes"] == ["MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM"], b)
    check("matched_rules lists all matched", b["matched_rules"] == ["A", "B", "C"], b)
    e2 = dict(e, received_at=ts(5))
    r = await c.post("/decide", content=json.dumps(e2))
    check("duplicate with different received_at replays", r.status_code == 200 and r.json() == b, r.json())
    e3 = dict(e, amount=101)
    r = await c.post("/decide", content=json.dumps(e3))
    check("different payload still mismatches", r.json() == {"error": "PAYLOAD_MISMATCH"}, r.json())
    print(f"\n{fails} failures (incl. clarifications)")
    await c.aclose()


asyncio.run(clarifications())

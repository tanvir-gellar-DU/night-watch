"""Concurrent nights against a live URL: fresh (uncached) rules, rush of withdrawals, latency check.

usage: python -m tests.load URL [nights]
"""
import asyncio
import json
import random
import sys
import time
import uuid

import httpx

URL = sys.argv[1]
NIGHTS = int(sys.argv[2]) if len(sys.argv) > 2 else 8
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}
lat = []
fails = []


def ts(m):
    h, mm = divmod(m, 60)
    return f"2026-12-10T{22 + h:02d}:{mm:02d}:00+06:00"


def ev(sid, seq, typ, minute, **kw):
    e = {"session_id": sid, "seq": seq, "type": typ, "ts": ts(minute), "received_at": ts(minute)}
    e.update(kw)
    return e


def tr(sid, seq, minute, amount):
    return ev(sid, seq, "TRANSFER", minute, customer=CUST, account_id="A-1", amount=amount, rail="NPSB",
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": "X-9", "bank": "B", "name": "N", "first_seen": None})


async def post(c, e):
    t0 = time.time()
    r = await c.post("/decide", content=json.dumps(e))
    lat.append(time.time() - t0)
    return r.status_code, r.json()


async def night(c, k):
    sid = f"LOAD-{uuid.uuid4().hex[:8]}"
    big = 40000 + random.randint(1, 9999)  # unique threshold -> uncached text
    rules = {"version": "L", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        {"id": "R-1", "priority": 10, "enabled": True,
         "text": f"If the amount is {big} Taka or more and it's a transfer to a payee they have never paid before, "
                 f"hold it for the analysts as mule activity, and keep checking the rest."},
        {"id": "R-2", "priority": 20, "enabled": True,
         "text": f"Decline it as an account takeover and don't check any further rules when the account already "
                 f"made {k + 3} or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
                 f"in the 30 minutes before this one."}]}
    cfg = {"night_start": ts(0), "night_end": ts(100), "hold_capacity_per_hour": 50, "gap_timeout_ms": 1500,
           "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10_000_000}],
           "rules": {"version": "L0", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}
    st, b = await post(c, ev(sid, 1, "SESSION_START", 0, config=cfg))
    st, b = await post(c, ev(sid, 2, "RULES_UPDATE", 1, rules=rules))
    st, b = await post(c, tr(sid, 3, 2, big))
    if b.get("decision") != "HOLD" or b.get("matched_rules") != ["R-1"]:
        fails.append((sid, "big hold", b))
    # rush: 25 concurrent transfers at minute 3, shuffled
    evs = [tr(sid, s, 3, 100) for s in range(4, 29)]
    random.shuffle(evs)
    res = await asyncio.gather(*(post(c, e) for e in evs))
    by = {e["seq"]: b for e, (st, b) in zip(evs, res)}
    # seq 3 counts as an outgoing payment too; R-2 fires once k+3 earlier OUT exist in 30 min
    for s in range(4, 29):
        earlier = s - 3
        want = "DECLINE" if earlier >= k + 3 else "APPROVE"
        if by[s].get("decision") != want:
            fails.append((sid, f"seq {s} want {want}", by[s]))
            break
    await post(c, ev(sid, 29, "SESSION_END", 4))


async def main():
    async with httpx.AsyncClient(base_url=URL, timeout=15, limits=httpx.Limits(max_connections=1000, max_keepalive_connections=1000)) as c:
        t0 = time.time()
        await asyncio.gather(*(night(c, k) for k in range(NIGHTS)))
        print(f"{NIGHTS} nights, {len(lat)} requests in {time.time() - t0:.1f}s; "
              f"max latency {max(lat):.2f}s, p50 {sorted(lat)[len(lat) // 2]:.2f}s")
    print("failures:", len(fails))
    for f in fails[:5]:
        print(" ", f)


asyncio.run(main())

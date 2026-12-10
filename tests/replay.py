"""Replay a night file against the app (in-process, or a live URL) and diff responses.

usage: python -m tests.replay NIGHT.json [--url https://...] [--seed]
  --seed  preload the documented P-03 compiled rules (no LLM needed)
"""
import asyncio
import json
import sys

import httpx

SEED = {
    "R-ATO-02": {"when": {"all": [
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        {"fact": "counterparty.is_new", "op": "eq", "value": True},
        {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
                 {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
        "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True, "stop": True},
    "R-ATO-03": {"when": {"all": [
        {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
        {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
        "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False, "stop": False},
}

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def diff(exp_status, exp, st, got):
    errs = []
    if st != exp_status:
        errs.append(f"status {st} != {exp_status}")
    if "error" in exp:
        if got.get("error") != exp["error"]:
            errs.append(f"error {got.get('error')} != {exp['error']}")
        return errs
    for k in GRADED:
        if exp.get(k) != got.get(k):
            errs.append(f"{k}: got {got.get(k)!r} want {exp.get(k)!r}")
    for k, v in (exp.get("facts") or {}).items():
        gv = (got.get("facts") or {}).get(k)
        if gv != v or type(gv) is not type(v):
            errs.append(f"facts.{k}: got {gv!r} want {v!r}")
    return errs


async def run(path, url=None, seed=False):
    night = json.load(open(path))
    import uuid
    suffix = "-" + uuid.uuid4().hex[:8]
    for d in night["deliveries"]:
        d["event"]["session_id"] = d["event"]["session_id"] + suffix
    if url:
        client = httpx.AsyncClient(base_url=url, timeout=10)
    else:
        from app import compiler, main
        if seed:
            for d in night["deliveries"]:
                ev = d["event"]
                rs = ev.get("rules") or (ev.get("config") or {}).get("rules") or {}
                for r in rs.get("rules", []):
                    if r["id"] in SEED:
                        compiler._cache[r["text"]] = SEED[r["id"]]
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t", timeout=10)

    ok = bad = 0
    dels = night["deliveries"]
    i = 0
    while i < len(dels):
        d = dels[i]
        if d.get("wave") == "seq":
            group = [d]
            i += 1
        else:
            group = [d]
            j = i + 1
            while j < len(dels) and dels[j].get("wave") == d.get("wave") and dels[j].get("block") == d.get("block"):
                group.append(dels[j])
                j += 1
            i = j

        async def send(dd, delay):
            await asyncio.sleep(delay)
            r = await client.post("/decide", content=json.dumps(dd["event"]))
            return dd, r

        res = await asyncio.gather(*(send(dd, k * 0.05) for k, dd in enumerate(group)))
        for dd, r in res:
            errs = diff(dd["status"], dd["body"], r.status_code, r.json())
            seq = dd["event"].get("seq")
            if errs:
                bad += 1
                print(f"FAIL seq={seq} {dd['event'].get('type')}: " + "; ".join(errs))
            else:
                ok += 1
                print(f"ok   seq={seq} {dd['event'].get('type')}")
    print(f"\n{ok} ok, {bad} failed")
    await client.aclose()
    return bad


if __name__ == "__main__":
    args = sys.argv[1:]
    url = args[args.index("--url") + 1] if "--url" in args else None
    sys.exit(1 if asyncio.run(run(args[0], url, "--seed" in args)) else 0)

"""Per-night state, features, rule evaluation and the decision pipeline (Problem Statement §10)."""
import asyncio
import logging
import os
import time
import unicodedata
from datetime import date, datetime, timezone, timedelta

from . import compiler
from .keywords import BUILTINS, EVENT_FIELDS, FEATURES, GRADED_FACTS, IN_TYPES, MONEY_TYPES, OUT_TYPES
from .validation import parse_ts

log = logging.getLogger("engine")

DHAKA = timezone(timedelta(hours=6))
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
# How to combine several matched non-stop rules (spec is silent): "severity" or "first" or "last"
COMBINE = os.environ.get("COMBINE", "severity")
# Time budget for one request, from its arrival, before we answer without unfinished rule compiles.
EVENT_BUDGET = float(os.environ.get("EVENT_BUDGET", "7.0"))
GAP_MIN = float(os.environ.get("GAP_MIN", "2.5"))

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def getp(obj, path):
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def tkey(v):
    """Equality key where values of different JSON types differ (True != 1)."""
    return (type(v).__name__, v)


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def nfc_lower(s):
    return unicodedata.normalize("NFC", s).lower()


# ---------------------------------------------------------------- rulesets
class Ruleset:
    def __init__(self, raw):
        raw = raw if isinstance(raw, dict) else {}
        self.version = raw.get("version")
        d = raw.get("default") if isinstance(raw.get("default"), dict) else {}
        self.default = {"decision": d.get("decision", "APPROVE"), "reason": d.get("reason", "NONE")}
        rules = [r for r in (raw.get("rules") or []) if isinstance(r, dict)]
        rules = [r for r in rules if r.get("enabled") is True]
        rules.sort(key=lambda r: (r.get("priority", 0), str(r.get("id", ""))))
        self.rules = rules
        self.texts = [r.get("text", "") for r in rules]
        self.task = None

    def start(self):
        if self.task is None:
            self.task = asyncio.ensure_future(compile_with_retry(self.texts))
        return self

    async def compiled(self, deadline):
        """Compiled enabled rules in evaluation order; rules not ready by deadline are skipped."""
        self.start()
        if not self.task.done():
            remaining = deadline - time.monotonic()
            if remaining > 0:
                await asyncio.wait([self.task], timeout=remaining)
        out = []
        for r, text in zip(self.rules, self.texts):
            c = compiler._cache.get(text)
            if c is not None:
                out.append(dict(c, id=r["id"]))
            else:
                log.error("rule %s not compiled (yet); skipped for this event", r.get("id"))
        return out


async def compile_with_retry(texts, total=180.0):
    """Keep trying (rate limits clear within a minute) until every text compiles or time is up."""
    t_end = time.monotonic() + total
    delay = 3.0
    while True:
        res = await compiler.compile_texts(texts)
        missing = [t for t in texts if res.get(t) is None]
        if not missing or time.monotonic() > t_end:
            return
        await asyncio.sleep(delay)
        delay = min(delay * 1.5, 20.0)
        texts = missing


# ---------------------------------------------------------------- conditions
def leaf_facts(cond, acc):
    if "all" in cond:
        for c in cond["all"]:
            leaf_facts(c, acc)
    elif "any" in cond:
        for c in cond["any"]:
            leaf_facts(c, acc)
    elif "not" in cond:
        leaf_facts(cond["not"], acc)
    else:
        acc.append(cond["fact"])
    return acc


def _same_type(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if is_num(a) or is_num(b):
        return is_num(a) and is_num(b)
    return type(a) is type(b)


def eval_leaf(fact, op, val):
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    if op in ("eq", "neq"):
        if val is None or not _same_type(fact, val):
            return False
        return (fact == val) if op == "eq" else (fact != val)
    if op in ("gt", "gte", "lt", "lte"):
        if not is_num(fact) or not is_num(val):
            return False
        return {"gt": fact > val, "gte": fact >= val, "lt": fact < val, "lte": fact <= val}[op]
    if op in ("in", "not_in"):
        if not isinstance(val, list):
            return False
        hit = any(_same_type(fact, x) and fact == x for x in val)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(val, list):
            return False
        f = nfc_lower(fact)
        return any(isinstance(x, str) and nfc_lower(x) in f for x in val)
    return False


def eval_cond(cond, get):
    if "all" in cond:
        return all(eval_cond(c, get) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, get) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], get)
    return eval_leaf(get(cond["fact"]), cond["op"], cond.get("value"))


# ---------------------------------------------------------------- session
class Session:
    def __init__(self, start_event):
        cfg = start_event["config"]
        self.id = start_event["session_id"]
        self.cfg = cfg
        # Late copies of dropped events arrive >= 4 s after the slot is given up, so waiting a bit
        # longer than the configured gap is safe and absorbs network jitter on in-flight events.
        self.gap_s = max(cfg.get("gap_timeout_ms", 1500) / 1000.0, GAP_MIN)
        self.capacity = cfg.get("hold_capacity_per_hour", 0)
        self.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen = set()
        self.cap_used = {}
        self.history = []
        self.money = {}        # seq -> info for money events
        self.fraud_payees = set()
        self.ruleset = Ruleset({})
        # sequencing
        self.next_seq = 1
        self.responses = {}    # seq -> (status, body, key)
        self.buffer = {}       # seq -> dict(key, event, fut, arrival)
        self.given_up = set()
        self.arrived = asyncio.Event()
        self.drain_task = None

    # ---------------- sequencing
    async def submit(self, e, key):
        s = e["seq"]
        if s in self.responses:
            st, body, k = self.responses[s]
            return (st, body) if k == key else (409, {"error": "PAYLOAD_MISMATCH"})
        if s in self.buffer:
            p = self.buffer[s]
            if p["key"] != key:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(p["fut"])
        if s in self.given_up or s < self.next_seq:
            return 409, {"error": "STALE_SEQ"}
        fut = asyncio.get_running_loop().create_future()
        self.buffer[s] = {"key": key, "event": e, "fut": fut, "arrival": time.monotonic()}
        if e["type"] == "RULES_UPDATE":  # start compiling now, even before its turn
            asyncio.ensure_future(_quiet(compile_with_retry(Ruleset(e.get("rules")).texts)))
        self.arrived.set()
        if self.drain_task is None or self.drain_task.done():
            self.drain_task = asyncio.ensure_future(self._drain())
        return await asyncio.shield(fut)

    async def _drain(self):
        stuck_since = None
        while True:
            self.arrived.clear()
            if self.next_seq in self.buffer:
                p = self.buffer[self.next_seq]
                try:
                    st, body = await self.process(p["event"], p["arrival"])
                except Exception:
                    log.exception("processing failed")
                    st, body = 500, {"error": "INTERNAL"}
                self.responses[self.next_seq] = (st, body, p["key"])
                del self.buffer[self.next_seq]
                if not p["fut"].done():
                    p["fut"].set_result((st, body))
                self.next_seq += 1
                stuck_since = None
                continue
            if not self.buffer:
                return
            now = time.monotonic()
            if stuck_since is None:
                stuck_since = now
            remaining = stuck_since + self.gap_s - now
            if remaining > 0:
                try:
                    await asyncio.wait_for(self.arrived.wait(), remaining)
                except asyncio.TimeoutError:
                    pass
                continue
            # give up every missing seq below the lowest buffered one
            low = min(self.buffer)
            for s in range(self.next_seq, low):
                self.given_up.add(s)
            log.info("session %s gave up seqs %d..%d", self.id, self.next_seq, low - 1)
            self.next_seq = low
            stuck_since = None

    # ---------------- processing
    async def process(self, e, arrival):
        e = dict(e)
        e["_t"] = parse_ts(e["ts"])
        typ = e["type"]
        if typ == "SESSION_START":
            self.ruleset = Ruleset(self.cfg.get("rules")).start()
            body = dict(ACK)
        elif typ == "RULES_UPDATE":
            self.ruleset = Ruleset(e.get("rules")).start()
            body = dict(ACK)
        elif typ == "ANALYST_VERDICT":
            self._verdict(e)
            body = dict(ACK)
        elif typ in MONEY_TYPES:
            body = await self._money(e, arrival)
        else:
            body = dict(ACK)
        self.history.append(e)
        return 200, body

    def _verdict(self, e):
        info = self.money.get(e["ref_seq"])
        if info is None:
            return
        if e["verdict"] == "FRAUD" and info["type"] == "TRANSFER" and info.get("cp"):
            self.fraud_payees.add(info["cp"])
        if info["decision"] == "HOLD" and info.get("open"):
            info["open"] = False
            if e["verdict"] == "FRAUD":
                self.balances[info["account"]] += info["amount"]
            else:
                if info.get("internal_to"):
                    self.balances[info["internal_to"]] += info["amount"]

    async def _money(self, e, arrival):
        typ, acct, amount = e["type"], e["account_id"], e["amount"]
        cp = getp(e, "counterparty.account_id") if typ == "TRANSFER" else None
        internal_to = cp if typ == "TRANSFER" and e.get("rail") == "INTERNAL" else None
        info = {"type": typ, "account": acct, "amount": amount, "cp": cp, "internal_to": internal_to}
        self.money[e["seq"]] = info

        def done(decision, reasons, matched, actions, facts, expl):
            info["decision"] = decision
            body = {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
                    "actions": actions, "balance_after": self.balances[acct], "explanation": expl}
            if facts is not None:
                body["facts"] = facts
            return body

        # 1. money in
        if typ in IN_TYPES:
            self.balances[acct] += amount
            return done("APPROVE", ["NONE"], [], [], None, f"APPROVE: incoming {typ} of {amount} credited.")
        # 2. frozen
        if acct in self.frozen:
            return done("DECLINE", ["ACCOUNT_FROZEN"], [], [], None, f"DECLINE: account {acct} is frozen.")
        # 3. funds
        bal = self.balances[acct]
        if bal < amount:
            return done("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], None,
                        f"DECLINE: available balance {bal} is lower than amount {amount}.")
        # 4. rules
        rules = await self.ruleset.compiled(arrival + EVENT_BUDGET)
        ctx = FactContext(self, e, bal)
        matched = []
        for r in rules:
            if eval_cond(r["when"], ctx.get):
                matched.append(r)
                if r["stop"]:
                    break
        if matched:
            if COMBINE == "first":
                decision = matched[0]["decision"]
            elif COMBINE == "last":
                decision = matched[-1]["decision"]
            else:
                decision = max((r["decision"] for r in matched), key=lambda d: SEVERITY[d])
            # Organizer clarification: reasons only from matched rules whose decision is the winning one.
            reasons = []
            for r in matched:
                if r["decision"] == decision and r["reason"] != "NONE" and r["reason"] not in reasons:
                    reasons.append(r["reason"])
            reasons = reasons or ["NONE"]
        else:
            decision = self.ruleset.default["decision"]
            reasons = [self.ruleset.default["reason"]]
        matched_ids = [r["id"] for r in matched]
        # facts
        names = []
        for r in rules:
            for f in leaf_facts(r["when"], []):
                if f in GRADED_FACTS and f not in names:
                    names.append(f)
        facts = {n: ctx.get(n) for n in names}
        # 5. hold capacity
        hour = (e["_t"] + 6 * 3600) // 3600
        if decision == "HOLD":
            if self.cap_used.get(hour, 0) >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.cap_used[hour] = self.cap_used.get(hour, 0) + 1
        # 6. freeze
        actions = []
        if decision == "DECLINE" and any(r["decision"] == "DECLINE" and r["freeze"] for r in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)
        # 7. apply
        if decision == "APPROVE":
            self.balances[acct] -= amount
            if internal_to:
                self.balances[internal_to] += amount
        elif decision == "HOLD":
            self.balances[acct] -= amount
            info["open"] = True
        fact_txt = ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())
        by = ("by " + ", ".join(matched_ids)) if matched_ids else "by default"
        expl = f"{decision} {by} ({', '.join(reasons)})" + (f"; facts: {fact_txt}." if fact_txt else ".")
        return done(decision, reasons, matched_ids, actions, facts, expl)


def _fmt(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


async def _quiet(coro):
    try:
        await coro
    except Exception:
        pass


# ---------------------------------------------------------------- facts
class FactContext:
    def __init__(self, sess, e, balance_before):
        self.s, self.e, self.bal = sess, e, balance_before
        self.memo = {}

    def get(self, name):
        if name in self.memo:
            return self.memo[name]
        v = self._compute(name)
        self.memo[name] = v
        return v

    def _compute(self, name):
        e = self.e
        if name in EVENT_FIELDS:
            return getp(e, name[len("event."):])
        if name in FEATURES:
            return feature(FEATURES[name], e, self.s.history)
        if name in BUILTINS:
            return self._builtin(name)
        return None

    def _builtin(self, name):
        e, typ = self.e, self.e["type"]
        out = typ in OUT_TYPES
        if name == "account.balance":
            return self.bal if out else None
        if name == "txn.hour":
            return ((e["_t"] + 6 * 3600) // 3600) % 24 if out else None
        if name == "txn.geo_is_home":
            if not out or e.get("geo") is None:
                return None
            return e["geo"] == getp(e, "customer.home_geo")
        if name == "txn.amount_pct_of_monthly_avg":
            if not out:
                return None
            avg = getp(e, "customer.avg_monthly_out") or 0
            return (e["amount"] * 100) // max(1, avg)
        if typ != "TRANSFER":
            return None
        cp = e.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            today = datetime.fromtimestamp(e["_t"], DHAKA).date()
            return (today - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in self.s.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cid, cpa = getp(e, "customer.id"), cp.get("account_id")
            for p in reversed(self.s.history):
                if (p["type"] == "BENEFICIARY_ADD" and getp(p, "customer.id") == cid
                        and getp(p, "beneficiary.account_id") == cpa):
                    return (e["_t"] - p["_t"]) // 60
            return None
        return None


def feature(spec, e, history):
    key = spec["key"]
    kv = getp(e, key)
    if kv is None:
        return None
    kk = tkey(kv)
    t = e["_t"]
    types, filt, window = spec["types"], spec["filt"], spec["window"]
    lo = t - window * 60 if window is not None else None
    cands = []
    for p in history:
        if p["type"] not in types:
            continue
        pv = getp(p, key)
        if pv is None or tkey(pv) != kk:
            continue
        if lo is not None and not (lo <= p["_t"] <= t):
            continue
        if filt and not filt(p):
            continue
        cands.append(p)
    if spec["cur"] and e["type"] in types and (not filt or filt(e)):
        cands.append(e)
    agg = spec["agg"]
    if agg == "count":
        return len(cands)
    if agg.startswith("distinct:"):
        path = agg.split(":", 1)[1]
        return len({tkey(v) for v in (getp(p, path) for p in cands) if v is not None})
    if agg == "sum":
        return sum(p["amount"] for p in cands if is_num(p.get("amount")))
    if agg == "max":
        vals = [p["amount"] for p in cands if is_num(p.get("amount"))]
        return max(vals) if vals else None
    if agg == "mins_since":
        return (t - cands[-1]["_t"]) // 60 if cands else None
    if agg.startswith("latest:"):
        return getp(cands[-1], agg.split(":", 1)[1]) if cands else None
    return None

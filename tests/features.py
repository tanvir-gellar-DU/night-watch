"""Direct checks of feature/built-in semantics on hand-built histories."""
from app.engine import FactContext
from app.keywords import FEATURES
from app.validation import parse_ts

fails = 0
def T(m): h, mm = divmod(m, 60); return f"2026-12-10T{22+h:02d}:{mm:02d}:00+06:00"
C = {"id": "C-1", "home_geo": "Dhaka", "avg_monthly_out": 0}
def E(typ, m, **kw):
    e = {"type": typ, "ts": T(m), "customer": dict(C), **kw}; e["_t"] = parse_ts(e["ts"]); return e
class S: pass
def ctx(hist, cur, bal=1000):
    s = S(); s.history = hist; s.fraud_payees = {"X-BAD"}; return FactContext(s, cur, bal)
def chk(name, got, want):
    global fails
    ok = got == want and type(got) is type(want)
    print(("ok   " if ok else "FAIL ") + f"{name}: got {got!r} want {want!r}")
    fails += not ok

tr = lambda m, amt=100, cp="X-1", acct="A-1", memo=None, fs=None, dev="D-1": E("TRANSFER", m, account_id=acct, amount=amt, device_id=dev, geo="Dhaka", rail="NPSB", counterparty={"account_id": cp, "first_seen": fs}, **({"memo": memo} if memo is not None else {}))
card = lambda m, amt, cid="K-1": E("CARD_TXN", m, account_id="A-1", amount=amt, card_id=cid)
login = lambda m, ok, dev="D-1", cid="C-1": dict(E("LOGIN", m, device_id=dev, success=ok), customer={"id": cid})

# window edges: event exactly 10 min before counts; 11 min doesn't
cur = tr(30)
c = ctx([tr(19), tr(20), tr(29)], cur)
chk("out_count_10m both ends", c.get("f.out_count_10m"), 2)
chk("out_sum_30m excludes current", c.get("f.out_sum_30m"), 300)
chk("out_sum_30m_inc includes current", ctx([tr(19), tr(20), tr(29)], tr(30, 500)).get("f.out_sum_30m_inc"), 800)
chk("mins_since_out", c.get("f.mins_since_out"), 1)
chk("out_count empty -> 0", ctx([], cur).get("f.out_count_10m"), 0)
chk("tr_max_60m empty -> missing", ctx([], cur).get("f.tr_max_60m"), None)
# senders INC vs payers not INC
h = [tr(10, acct="A-2"), tr(12, acct="A-3"), tr(13, acct="A-2")]
chk("senders_15m INC", ctx(h, tr(20, acct="A-1")).get("f.senders_15m"), 3)
chk("payers_60m not INC", ctx(h, tr(20, acct="A-1")).get("f.payers_60m"), 2)
chk("senders_15m own account counted once", ctx(h, tr(20, acct="A-2")).get("f.senders_15m"), 2)
# card features
hc = [card(1, 50), card(5, 80), card(8, 500), card(9, 30, "K-2")]
chk("small_card_10m", ctx(hc, card(10, 1000)).get("f.small_card_10m"), 2)
chk("card_max_120m INC", ctx(hc, card(10, 1000)).get("f.card_max_120m"), 1000)
chk("card_max_30m not INC", ctx(hc, card(10, 1000)).get("f.card_max_30m"), 500)
chk("card_cnt_5m", ctx(hc, card(10, 1)).get("f.card_cnt_5m"), 2)
# logins
hl = [login(0, False), login(5, False, "D-2"), login(6, True), login(7, False, cid="C-9")]
cur = tr(20)
chk("failed_logins_20m", ctx(hl, cur).get("f.failed_logins_20m"), 2)
chk("failed_25m", ctx(hl, cur).get("f.failed_25m"), 2)
chk("mins_since_fail", ctx(hl, cur).get("f.mins_since_fail"), 15)
chk("mins_since_login", ctx(hl, cur).get("f.mins_since_login"), 14)
chk("devices_60m distinct", ctx(hl, cur).get("f.devices_60m"), 2)
chk("dev_fail_30m (device D-1, any customer)", ctx(hl, cur).get("f.dev_fail_30m"), 2)
chk("dev_people_60m", ctx(hl, cur).get("f.dev_people_60m"), 2)
chk("card feature on transfer -> missing", ctx(hl, cur).get("f.card_30m"), None)
# memos: latest earlier transfer without memo -> missing (no fallback)
chk("last_memo latest has none", ctx([tr(1, memo="hi"), tr(2)], tr(3)).get("f.last_memo"), None)
chk("last_memo", ctx([tr(1), tr(2, memo="Taka pathao")], tr(3)).get("f.last_memo"), "Taka pathao")
# new-payee sum
chk("out_new_sum_90m", ctx([tr(1, 100, fs=None), tr(2, 200, fs="2026-01-01")], tr(3)).get("f.out_new_sum_90m"), 100)
# built-ins
b = tr(30, amt=150, fs="2026-12-01")
chk("first_seen_days", ctx([], b).get("counterparty.first_seen_days"), 9)
chk("is_new false", ctx([], b).get("counterparty.is_new"), False)
chk("pct avg=0 -> max(1)", ctx([], b).get("txn.amount_pct_of_monthly_avg"), 15000)
chk("txn.hour", ctx([], b).get("txn.hour"), 22)
chk("geo_is_home", ctx([], b).get("txn.geo_is_home"), True)
chk("confirmed_fraud", ctx([], tr(30, cp="X-BAD")).get("counterparty.confirmed_fraud"), True)
chk("balance", ctx([], b, 777).get("account.balance"), 777)
ba = dict(E("BENEFICIARY_ADD", 10), beneficiary={"account_id": "X-1"})
chk("mins_since_beneficiary_add", ctx([ba], tr(25)).get("counterparty.mins_since_beneficiary_add"), 15)
chk("cp facts missing on card", ctx([], card(1, 5)).get("counterparty.is_new"), None)
chk("geo_is_home missing on card", ctx([], card(1, 5)).get("txn.geo_is_home"), None)
chk("event.memo absent -> missing", ctx([], b).get("event.memo"), None)
chk("undefined -> missing", ctx([], b).get("undefined.risk"), None)
print(f"\n{fails} failures")

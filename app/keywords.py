"""Keyword table (Rule Language §2): event fields, built-in facts and feature specs."""

OUT_TYPES = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN_TYPES = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_TYPES = OUT_TYPES + IN_TYPES

EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out", "event.customer.home_geo",
    "event.geo", "event.device_id", "event.rail", "event.memo", "event.counterparty.account_id",
    "event.counterparty.bank", "event.counterparty.name", "event.counterparty.first_seen",
    "event.agent_id", "event.card_id", "event.merchant.id", "event.merchant.category",
    "event.merchant.country", "event.entry_mode", "event.biller_category", "event.source",
    "event.source_country", "event.success", "event.old_device_id", "event.new_device_id",
    "event.method", "event.beneficiary.account_id", "event.beneficiary.bank",
    "event.beneficiary.name", "event.ref_seq", "event.verdict",
    # envelope (generic "any field of the current event")
    "event.seq", "event.ts", "event.session_id",
}

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

# Feature spec fields:
#   types: event types that count
#   key: path shared with current event
#   window: minutes or None
#   cur: whether current event also counts (if it qualifies)
#   agg: count | distinct:<path> | sum | max | mins_since | latest:<path>
#   empty: value when nothing counts (0 or None)
#   filt: optional filter fn(event)->bool
ACC = "account_id"
CUST = "customer.id"
CARD = "card_id"
DEV = "device_id"
CP = "counterparty.account_id"


def _failed(e):
    return e.get("success") is False


def _ok(e):
    return e.get("success") is True


def _big(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= 10000


def _small(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= 100


def _cp_new(e):
    cp = e.get("counterparty")
    return not isinstance(cp, dict) or cp.get("first_seen") is None


def F(types, key, window, cur, agg, empty, filt=None):
    return dict(types=types, key=key, window=window, cur=cur, agg=agg, empty=empty, filt=filt)


FEATURES = {
    "f.agents_90m": F(("MFS_CASHOUT",), ACC, 90, True, "distinct:agent_id", 0),
    "f.bills_20m": F(("BILL_PAY",), ACC, 20, False, "count", 0),
    "f.card_30m": F(("CARD_TXN",), CARD, 30, False, "count", 0),
    "f.card_cnt_5m": F(("CARD_TXN",), CARD, 5, False, "count", 0),
    "f.card_count_10m": F(("CARD_TXN",), CARD, 10, False, "count", 0),
    "f.card_max_120m": F(("CARD_TXN",), CARD, 120, True, "max", None),
    "f.card_max_30m": F(("CARD_TXN",), CARD, 30, False, "max", None),
    "f.card_txn_15m": F(("CARD_TXN",), CARD, 15, False, "count", 0),
    "f.cash_count_60m": F(("MFS_CASHOUT",), CUST, 60, False, "count", 0),
    "f.cash_max_45m": F(("MFS_CASHOUT",), ACC, 45, False, "max", None),
    "f.cashouts_10m": F(("MFS_CASHOUT",), ACC, 10, False, "count", 0),
    "f.cp_senders_30m": F(("TRANSFER",), CP, 30, True, "distinct:account_id", 0),
    "f.cust_amt_60m": F(("TRANSFER", "LOGIN"), CUST, 60, False, "sum", 0),
    "f.dev_big_60m": F(("TRANSFER", "MFS_CASHOUT"), DEV, 60, False, "count", 0, _big),
    "f.dev_fail_30m": F(("LOGIN",), DEV, 30, False, "count", 0, _failed),
    "f.dev_people_60m": F(("LOGIN", "TRANSFER"), DEV, 60, False, "distinct:customer.id", 0),
    "f.devices_60m": F(("LOGIN",), CUST, 60, False, "distinct:device_id", 0),
    "f.failed_25m": F(("LOGIN",), CUST, 25, False, "count", 0, _failed),
    "f.last_memo": F(("TRANSFER",), ACC, None, False, "latest:memo", None),
    "f.last_out_memo": F(("TRANSFER", "MFS_CASHOUT"), ACC, None, False, "latest:memo", None),
    "f.last_reset_method": F(("PASSWORD_RESET",), CUST, None, False, "latest:method", None),
    "f.mins_since_device_change": F(("DEVICE_CHANGE",), CUST, None, False, "mins_since", None),
    "f.mins_since_fail": F(("LOGIN",), CUST, None, False, "mins_since", None, _failed),
    "f.mins_since_login": F(("LOGIN",), CUST, None, False, "mins_since", None, _ok),
    "f.mins_since_out": F(OUT_TYPES, ACC, None, False, "mins_since", None),
    "f.mins_since_reset": F(("PASSWORD_RESET",), CUST, None, False, "mins_since", None),
    "f.mins_since_sim_swap": F(("SIM_SWAP",), CUST, None, False, "mins_since", None),
    "f.new_device": F(("DEVICE_CHANGE",), CUST, None, False, "latest:new_device_id", None),
    "f.out_cnt_60m": F(OUT_TYPES, ACC, 60, False, "count", 0),
    "f.out_new_sum_90m": F(("TRANSFER",), ACC, 90, False, "sum", 0, _cp_new),
    "f.out_sum_30m_inc": F(OUT_TYPES, ACC, 30, True, "sum", 0),
    "f.payers_60m": F(("TRANSFER",), CP, 60, False, "distinct:account_id", 0),
    "f.senders_15m": F(("TRANSFER",), CP, 15, True, "distinct:account_id", 0),
    "f.senders_to_cp_60m": F(("TRANSFER",), CP, 60, True, "distinct:account_id", 0),
    "f.small_card_10m": F(("CARD_TXN",), CARD, 10, False, "count", 0, _small),
    "f.tr_max_60m": F(("TRANSFER",), ACC, 60, False, "max", None),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = F(("LOGIN",), CUST, _n, False, "count", 0, _failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = F(OUT_TYPES, ACC, _n, False, "count", 0)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = F(OUT_TYPES, ACC, _n, False, "sum", 0)

GRADED_FACTS = BUILTINS | set(FEATURES)
ALL_KEYWORDS = EVENT_FIELDS | GRADED_FACTS

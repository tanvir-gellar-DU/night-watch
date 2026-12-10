"""Request validation (Problem Statement §7, §8.4). Returns an error code or None."""
import re
from datetime import datetime, date

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


class Invalid(Exception):
    def __init__(self, code):
        self.code = code


def parse_ts(s):
    """Return epoch seconds (int) or raise Invalid."""
    if not isinstance(s, str) or not TS_RE.match(s):
        raise Invalid("INVALID_FIELD")
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        raise Invalid("INVALID_FIELD")


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# kinds: str, int, nonneg, pos, bool, ts, obj, list, enum set, date_or_null
def _check(obj, name, kind, nullable=False):
    if name not in obj:
        raise Invalid("MISSING_FIELD")
    v = obj[name]
    if v is None:
        if nullable:
            return None
        raise Invalid("MISSING_FIELD")
    if kind == "str":
        ok = isinstance(v, str)
    elif kind == "int":
        ok = is_int(v)
    elif kind == "nonneg":
        ok = is_int(v) and v >= 0
    elif kind == "pos":
        ok = is_int(v) and v > 0
    elif kind == "bool":
        ok = isinstance(v, bool)
    elif kind == "ts":
        parse_ts(v)
        ok = True
    elif kind == "obj":
        ok = isinstance(v, dict)
    elif kind == "list":
        ok = isinstance(v, list)
    elif kind == "date":
        ok = isinstance(v, str) and bool(DATE_RE.match(v))
        if ok:
            try:
                date.fromisoformat(v)
            except ValueError:
                ok = False
    elif isinstance(kind, (set, frozenset)):
        ok = isinstance(v, str) and v in kind
    else:
        raise RuntimeError(kind)
    if not ok:
        raise Invalid("INVALID_FIELD")
    return v


def _customer(e):
    c = _check(e, "customer", "obj")
    _check(c, "id", "str")
    _check(c, "segment", SEGMENTS)
    _check(c, "age_band", AGE_BANDS)
    _check(c, "account_age_days", "nonneg")
    _check(c, "last_active_days", "nonneg")
    _check(c, "avg_monthly_out", "nonneg")
    _check(c, "home_geo", "str")


def _memo(e):
    if "memo" in e and e["memo"] is not None and not isinstance(e["memo"], str):
        raise Invalid("INVALID_FIELD")


def _ruleset(r):
    if not isinstance(r, dict):
        raise Invalid("INVALID_FIELD")
    if "rules" not in r or r["rules"] is None:
        raise Invalid("MISSING_FIELD")
    if not isinstance(r["rules"], list):
        raise Invalid("INVALID_FIELD")


def _v_money_base(e):
    _customer(e)
    _check(e, "account_id", "str")
    _check(e, "amount", "pos")


def _v_transfer(e):
    _v_money_base(e)
    _check(e, "rail", RAILS)
    _check(e, "device_id", "str")
    _check(e, "geo", "str")
    cp = _check(e, "counterparty", "obj")
    _check(cp, "account_id", "str")
    _check(cp, "bank", "str")
    _check(cp, "name", "str")
    _check(cp, "first_seen", "date", nullable=True)
    _memo(e)


def _v_card(e):
    _v_money_base(e)
    _check(e, "card_id", "str")
    m = _check(e, "merchant", "obj")
    _check(m, "id", "str")
    _check(m, "category", "str")
    _check(m, "country", "str")
    _check(e, "entry_mode", ENTRY_MODES)


def _v_cashout(e):
    _v_money_base(e)
    _check(e, "agent_id", "str")
    _check(e, "geo", "str")
    _memo(e)


def _v_bill(e):
    _v_money_base(e)
    _check(e, "biller_category", "str")


def _v_salary(e):
    _v_money_base(e)
    _check(e, "source", "str")


def _v_remit(e):
    _v_money_base(e)
    _check(e, "source_country", "str")


def _v_login(e):
    _customer(e)
    _check(e, "device_id", "str")
    _check(e, "geo", "str")
    _check(e, "success", "bool")


def _v_device_change(e):
    _customer(e)
    _check(e, "old_device_id", "str")
    _check(e, "new_device_id", "str")


def _v_reset(e):
    _customer(e)
    _check(e, "device_id", "str")
    _check(e, "method", "str")


def _v_benef(e):
    _customer(e)
    b = _check(e, "beneficiary", "obj")
    _check(b, "account_id", "str")
    _check(b, "bank", "str")
    _check(b, "name", "str")


def _v_verdict(e):
    _check(e, "ref_seq", "pos")
    _check(e, "verdict", VERDICTS)


def _v_rules(e):
    _ruleset(_check(e, "rules", "obj"))


def _v_start(e):
    c = _check(e, "config", "obj")
    _check(c, "night_start", "ts")
    _check(c, "night_end", "ts")
    _check(c, "hold_capacity_per_hour", "nonneg")
    _check(c, "gap_timeout_ms", "pos")
    accs = _check(c, "accounts", "list")
    for a in accs:
        if not isinstance(a, dict):
            raise Invalid("INVALID_FIELD")
        _check(a, "account_id", "str")
        _check(a, "customer_id", "str")
        _check(a, "balance", "int")
    _ruleset(_check(c, "rules", "obj"))


VALIDATORS = {
    "ANALYST_VERDICT": _v_verdict,
    "BENEFICIARY_ADD": _v_benef,
    "BILL_PAY": _v_bill,
    "CARD_TXN": _v_card,
    "DEVICE_CHANGE": _v_device_change,
    "LOGIN": _v_login,
    "MFS_CASHOUT": _v_cashout,
    "PASSWORD_RESET": _v_reset,
    "REMITTANCE_IN": _v_remit,
    "RULES_UPDATE": _v_rules,
    "SALARY_CREDIT": _v_salary,
    "SESSION_END": lambda e: None,
    "SESSION_START": _v_start,
    "SIM_SWAP": _customer,
    "TRANSFER": _v_transfer,
}


def validate_shape(e):
    """Structural validation independent of session state. Raises Invalid."""
    if not isinstance(e, dict):
        raise Invalid("MALFORMED_JSON")
    # envelope presence first
    for k in ("session_id", "seq", "type", "ts", "received_at"):
        if k not in e or e[k] is None:
            raise Invalid("MISSING_FIELD")
    if not isinstance(e["type"], str):
        raise Invalid("INVALID_FIELD")
    if e["type"] not in VALIDATORS:
        raise Invalid("UNKNOWN_TYPE")
    _check(e, "session_id", "str")
    _check(e, "seq", "pos")
    _check(e, "ts", "ts")
    _check(e, "received_at", "ts")
    if parse_ts(e["received_at"]) < parse_ts(e["ts"]):  # "never earlier than ts"
        raise Invalid("INVALID_FIELD")
    VALIDATORS[e["type"]](e)

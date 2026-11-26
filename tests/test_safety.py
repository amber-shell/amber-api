"""SEC-02: worker circuit breakers (pure functions of app/safety.py)."""
from datetime import datetime, timedelta

import app.safety as safety
from app.chain.deal_escrow import (
    OP_CANCEL, OP_DEPLOY, OP_EXTEND, OP_FAUCET, OP_REFUND, OP_RELAY, OP_RELEASE, OP_RETURN, OP_TOPUP, OP_WITHDRAW,
    OP_CONFIRM, RETRY_OPS,
)
from app.safety import find_breach, op_units, window_starts

U = 1_000_000   # 1 USDT in minimal units
LIMITS = {"hour": {"count": 3, "units": 300 * U}, "day": {"count": 5, "units": 400 * U}}


def usage(hc=0, hu=0, dc=0, du=0):
    return {"hour": {"count": hc, "units": hu * U}, "day": {"count": dc, "units": du * U}}


def test_within_limits():
    assert find_breach(usage(), 100 * U, LIMITS) is None
    assert find_breach(usage(2, 200, 2, 200), 100 * U, LIMITS) is None, "exactly up to the limit - allowed"


def test_count_per_hour():
    b = find_breach(usage(3, 30, 3, 30), 10 * U, LIMITS)
    assert b == {"window": "hour", "what": "count", "value": "4", "limit": "3"}


def test_usdt_per_hour():
    b = find_breach(usage(1, 250, 1, 250), 51 * U, LIMITS)
    assert b["window"] == "hour" and b["what"] == "usdt" and b["value"] == "301" and b["limit"] == "300"


def test_day_limits():
    assert find_breach(usage(0, 0, 5, 50), 1 * U, LIMITS)["window"] == "day"
    b = find_breach(usage(0, 0, 2, 350), 51 * U, LIMITS)
    assert b["window"] == "day" and b["what"] == "usdt"


def test_fractional_usdt():
    b = find_breach(usage(0, 299, 0, 299), int(1.5 * U), LIMITS)
    assert b["value"] == "300.5"


def test_op_units():
    assert op_units({"usdt": 5 * U, "amount": 1}) == 5 * U, "what the worker recorded comes first"
    assert op_units({"amount": 7}) == 7, "old operations - params.amount"
    assert op_units(None) == 0


def test_window_after_resume():
    now = datetime(2026, 11, 17, 12, 0)
    w = window_starts(now, None)
    assert w["hour"] == now - timedelta(hours=1) and w["day"] == now - timedelta(days=1)
    resumed = now - timedelta(minutes=10)
    w = window_starts(now, resumed)
    assert w["hour"] == resumed and w["day"] == resumed, "after the pause is lifted the count starts over"
    w = window_starts(now, now - timedelta(days=3))
    assert w["day"] == now - timedelta(days=1), "an old pause lift does not widen the window"


def test_which_ops():
    for op in (OP_RELEASE, OP_REFUND, OP_RETURN, *RETRY_OPS):
        assert op in safety.USDT_OUT_OPS and op in safety.PAUSE_OPS
    for op in (OP_RELAY, OP_TOPUP, OP_FAUCET):
        assert op in safety.PAUSE_OPS and op not in safety.USDT_OUT_OPS
    for op in (OP_DEPLOY, OP_CANCEL, OP_EXTEND, OP_WITHDRAW, OP_CONFIRM):
        assert op not in safety.PAUSE_OPS, f"{op} is a protective operation, the pause does not hold it"


def test_config_problem(monkeypatch):
    monkeypatch.setattr(safety, "SAFETY_USDT_PER_HOUR", safety.MAX_DEAL_AMOUNT - 1)
    assert safety.config_problems()
    monkeypatch.setattr(safety, "SAFETY_USDT_PER_HOUR", safety.MAX_DEAL_AMOUNT)
    assert safety.config_problems() == []


def test_adaptive_limits_grow_with_usual_load():
    """Limit = max(minimum, 3 x peak of past hours/days over 7 days); the current hour/day is not counted."""
    from datetime import datetime, timedelta
    from app.safety import adaptive_limits
    now = datetime(2026, 11, 19, 15, 30)
    base = {"hour": {"count": 20, "units": 2000 * U}, "day": {"count": 100, "units": 10000 * U}}
    assert adaptive_limits(base, [], now) == base, "no history - the minimum"
    # yesterday at 10:00 there was a peak: 30 payouts of 100 USDT in an hour
    yesterday = [(datetime(2026, 11, 18, 10, 5) + timedelta(seconds=i), 100 * U) for i in range(30)]
    lim = adaptive_limits(base, yesterday, now)
    assert lim["hour"] == {"count": 90, "units": 9000 * U}, "3 x the hourly peak"
    assert lim["day"] == {"count": 100, "units": 10000 * U}, "daily peak (30) x 3 = 90 < minimum 100 - the minimum"
    # a spike in the CURRENT hour does not raise its own threshold
    now_burst = [(datetime(2026, 11, 19, 15, 1) + timedelta(seconds=i), 100 * U) for i in range(500)]
    assert adaptive_limits(base, now_burst, now) == base
    # older than 7 days - not counted; factor 0 - disabled
    old = [(datetime(2026, 11, 1, 10, 0), 100 * U)] * 100
    assert adaptive_limits(base, old, now) == base
    assert adaptive_limits(base, yesterday, now, factor=0) == base


def test_fast_cycle():
    from datetime import datetime, timedelta
    from app.trust import fast_cycle
    t0 = datetime(2026, 11, 19, 12, 0)
    assert fast_cycle(t0, t0 + timedelta(minutes=3), t0 + timedelta(minutes=5), 10)
    assert not fast_cycle(t0, t0 + timedelta(minutes=11), t0 + timedelta(minutes=12), 10), "not submitted fast"
    assert not fast_cycle(t0, t0 + timedelta(minutes=3), t0 + timedelta(hours=2), 10), "not accepted fast"
    assert not fast_cycle(None, t0, t0, 10) and not fast_cycle(t0, t0, None, 10), "no \"Accept\" (auto-approval) - not fast"
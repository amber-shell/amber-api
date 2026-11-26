"""SEC-03 / SEC-04: pilot limits and gas-drain protection (pure functions of app/limits.py)."""
from datetime import datetime, timedelta
from decimal import Decimal

import app.limits as limits
from app.limits import amount_problem, streak_blocked

NOW = datetime(2026, 11, 16, 12, 0, 0)


def test_amount_bounds():
    assert amount_problem(limits.MIN_DEAL_AMOUNT) is None
    assert amount_problem(limits.MAX_DEAL_AMOUNT) is None
    assert amount_problem(limits.MIN_DEAL_AMOUNT - Decimal("0.000001")) == "amount_too_small"
    assert amount_problem(limits.MAX_DEAL_AMOUNT + Decimal("0.000001")) == "amount_too_large"


def test_streak():
    k = limits.CANCEL_STREAK_LIMIT
    recent = NOW - timedelta(hours=1)
    assert streak_blocked([("cancelled", recent)] * k, NOW), "K cancellations in a row, the last one recent - blocked"
    assert not streak_blocked([("cancelled", recent)] * (k - 1), NOW), "fewer than K - not blocked"
    assert not streak_blocked([("cancelled", recent)] * (k - 1) + [("completed", recent)], NOW), "a paid deal in the streak"
    assert not streak_blocked([("completed", recent)] + [("cancelled", recent)] * k, NOW), "the last one is paid - the streak is broken"
    old = NOW - limits.CANCEL_COOLDOWN - timedelta(minutes=1)
    assert not streak_blocked([("cancelled", old)] * k, NOW), "the pause has passed - allowed again"

"""Business analytics: visit mark rules and 5-minute online samples (app/analytics.py)."""
from datetime import datetime

from app.analytics import online_bucket, seen_update

T = datetime(2026, 11, 23, 12, 7, 31)


def test_first_visit_marks_both():
    assert seen_update(None, T) == (True, True)


def test_seen_throttled_within_5_minutes():
    assert seen_update(datetime(2026, 11, 23, 12, 3, 0), T) == (False, False)
    assert seen_update(datetime(2026, 11, 23, 12, 2, 31), T) == (True, False)   # exactly 5 minutes - update


def test_new_day_always_marks():
    # 23:59 yesterday -> 00:01 today: less than 5 minutes, but a new day - "seen today" is required
    assert seen_update(datetime(2026, 11, 22, 23, 59), datetime(2026, 11, 23, 0, 1)) == (True, True)


def test_online_bucket():
    assert online_bucket(T) == datetime(2026, 11, 23, 12, 5)
    assert online_bucket(datetime(2026, 11, 23, 12, 5)) == datetime(2026, 11, 23, 12, 5)
    assert online_bucket(datetime(2026, 11, 23, 23, 59, 59)) == datetime(2026, 11, 23, 23, 55)

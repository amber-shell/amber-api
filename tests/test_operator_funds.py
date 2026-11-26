"""Operator wallet TON reserve forecast (app/operator_funds.py)."""
from datetime import datetime, timedelta

from app.operator_funds import add_sample, forecast, running_low

T = 1_000_000_000          # 1 TON in nano
NOW = datetime(2026, 11, 22, 12, 0)


def history(points):
    """points: [(hours ago, TON)] -> state, as the watcher accumulates it."""
    state = None
    for hours_ago, ton in points:
        state = add_sample(state, int(ton * T), NOW - timedelta(hours=hours_ago))
    return state


def test_steady_spend():
    # 7 days, spending 1 TON a day: 10 -> 3
    state = history([(24 * d, 10 - (7 - d)) for d in range(7, -1, -1)])
    fc = forecast(state, NOW)
    assert fc["per_day"] == T and fc["days_left"] == 3.0
    assert running_low(fc)


def test_top_up_is_not_spend():
    # spending 0.5 a day, topped up by 20 in the middle - a top-up is not counted as spending
    state = history([(72, 5), (48, 4.5), (47, 24.5), (24, 24), (0, 23.5)])
    fc = forecast(state, NOW)
    assert fc["per_day"] == int(1.5 * T / 3)   # 1.5 TON over 3 days
    assert fc["days_left"] == 47.0 and not running_low(fc)


def test_too_little_data():
    fc = forecast(history([(3, 10), (0, 9)]), NOW)
    assert fc["per_day"] is None and fc["days_left"] is None and not running_low(fc)
    assert forecast(None, NOW)["balance"] is None


def test_no_spend():
    fc = forecast(history([(48, 5), (24, 5), (0, 5)]), NOW)
    assert fc["per_day"] is None and fc["days_left"] is None and fc["balance"] == 5 * T


def test_samples_hourly_and_trimmed():
    state = None
    for minutes in range(0, 180, 10):                      # every 10 min for 3 hours
        state = add_sample(state, 5 * T, NOW + timedelta(minutes=minutes))
    assert len(state["samples"]) == 3                      # into history - once an hour
    assert state["at"] == (NOW + timedelta(minutes=170)).isoformat()
    old = add_sample({"samples": [[(NOW - timedelta(days=9)).isoformat(), T]]}, 2 * T, NOW)
    assert old["samples"] == [[NOW.isoformat(), 2 * T]]    # older than 8 days - dropped

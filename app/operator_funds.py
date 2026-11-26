"""TON reserve on the operator wallet and the "days left" forecast.

Deal gas is paid by the operator wallet; the owner tops it up by hand (auto top-up from a treasury or converting fees
to TON would mean another hot key). To top up in advance rather than on an alarm:
- the watcher stores the balance in history once an hour (`system_state["operator_balance"]`, 8 days);
- spending per day = sum of balance DECREASES over the last 7 days / days observed (top-ups not counted);
- reserve for less than OPERATOR_FORECAST_DAYS (7) days -> warning `operator_balance_forecast` in Control
  (in the daily digest; the urgent alarm is still `operator_low_balance` below OPERATOR_LOW_BALANCE);
- Control shows the balance, spending per day and the forecast (GET /api/control/operator).
"""
import os
from datetime import datetime, timedelta

SAMPLE_EVERY = timedelta(hours=1)
KEEP = timedelta(days=8)
WINDOW = timedelta(days=7)
MIN_SPAN = timedelta(hours=12)   # less than that - spending cannot be computed honestly yet (one deal would distort the forecast)
FORECAST_DAYS = float(os.getenv("OPERATOR_FORECAST_DAYS", "7"))
STATE_KEY = "operator_balance"


def add_sample(state: dict | None, balance: int, now: datetime) -> dict:
    """New state: the current balance always; into history - at most once per SAMPLE_EVERY; older than KEEP - dropped."""
    samples = [s for s in (state or {}).get("samples", []) if now - datetime.fromisoformat(s[0]) <= KEEP]
    if not samples or now - datetime.fromisoformat(samples[-1][0]) >= SAMPLE_EVERY:
        samples.append([now.isoformat(), balance])
    return {"at": now.isoformat(), "balance": balance, "samples": samples}


def forecast(state: dict | None, now: datetime) -> dict:
    """Pure function (tests): {balance, per_day, days_left, span_hours}; per_day/days_left - None if there is too little
    data or no spending. Amounts in nano-TON."""
    if not state:
        return {"balance": None, "per_day": None, "days_left": None, "span_hours": 0}
    balance = state.get("balance")
    points = [(datetime.fromisoformat(at), value) for at, value in state.get("samples", [])
              if now - datetime.fromisoformat(at) <= WINDOW]
    if state.get("at") and balance is not None:
        current = (datetime.fromisoformat(state["at"]), balance)
        if not points or current[0] > points[-1][0]:
            points.append(current)
    span = points[-1][0] - points[0][0] if len(points) > 1 else timedelta(0)
    spent = sum(max(0, a[1] - b[1]) for a, b in zip(points, points[1:]))
    per_day = None
    if span >= MIN_SPAN and spent > 0:
        per_day = int(spent / (span.total_seconds() / 86400))
    days_left = round(balance / per_day, 1) if per_day and balance is not None else None
    return {"balance": balance, "per_day": per_day, "days_left": days_left,
            "span_hours": int(span.total_seconds() // 3600)}


def running_low(fc: dict) -> bool:
    return fc["days_left"] is not None and fc["days_left"] < FORECAST_DAYS

"""SEC-02: worker circuit breaker and payout pause.

  - Circuit breaker: at most N USDT payouts/refunds from escrows per hour and per day and at most X USDT
    per hour and per day. When exceeded -> the worker does NOT send, turns on the "Pause" itself, a critical
    `safety_limit` incident opens in Control, dispatchers get an urgent message. Normal deal flow does not grow that
    fast, while mass payouts are a sign of trouble: a bug in the code or someone queued forged operations (a web
    server or database compromise).
  - Pause: turned on by the owner or the deputy, turned off by the owner only (Control, with a required note). While
    the pause is on, the worker sends nothing that gives money to anyone other than an escrow: payouts, refunds,
    ReturnToCustomer, transfer retries (USDT from the escrow), as well as deposit delivery, TON for gas to customers
    and the tUSDT faucet (TON/tUSDT from the operator wallet to people). Protective operations that are free for
    people keep working: escrow deploy, cancel, emergency deadline extension, ConfirmDeposit, returning remaining GRAM
    to the operator.
  - Operations during the pause are NOT lost: they wait in the queue and run after the pause is lifted (the worker,
    as always, reads the escrow first - there will be no double send).
  - After the pause is lifted the circuit breaker counters start over (the owner looked and decided everything is
    fine); otherwise the pause would turn on again on the very first operation.

Honest limit: if the operator key is stolen, the circuit breaker will not stop the thief - they send commands to the
escrows directly, bypassing the worker. Key isolation (SEC-01) and the contract sending money only to three addresses
protect against that. The circuit breaker protects against bugs in our code and forged operations in the database.

Numbers are environment variables (by default the sums are derived from MAX_DEAL_AMOUNT, so that on dev with a large
deal limit the breaker does not get in the way of testing, and on prod with a 100 USDT limit it is strict):
  SAFETY_OPS_PER_HOUR    payouts/refunds per hour (default 20)
  SAFETY_OPS_PER_DAY     per day (default 100)
  SAFETY_USDT_PER_HOUR   USDT per hour (default 20 x MAX_DEAL_AMOUNT)
  SAFETY_USDT_PER_DAY    USDT per day (default 100 x MAX_DEAL_AMOUNT)
  SAFETY_ADAPTIVE_FACTOR the limit grows with load: max(minimum above, N x peak hour/day over 7 days); default 3
"""
import os
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chain.deal_escrow import (
    OP_ACTIVE, OP_FAUCET, OP_PENDING, OP_REFUND, OP_RELAY, OP_RELEASE, OP_RETURN, OP_SKIPPED, OP_TOPUP, RETRY_OPS,
)
from app.incidents import get_state, raise_incident, set_state
from app.limits import MAX_DEAL_AMOUNT
from app.models import ChainOperation
from app.terms import USDT_UNITS

# Operations that move USDT out of an escrow: the circuit breaker applies to them (count and sum)
USDT_OUT_OPS = (OP_RELEASE, OP_REFUND, OP_RETURN, *RETRY_OPS)
# Operations stopped by the pause: everything that gives money to anyone other than an escrow
PAUSE_OPS = (*USDT_OUT_OPS, OP_RELAY, OP_TOPUP, OP_FAUCET)

SAFETY_OPS_PER_HOUR = int(os.getenv("SAFETY_OPS_PER_HOUR", "20"))
SAFETY_OPS_PER_DAY = int(os.getenv("SAFETY_OPS_PER_DAY", "100"))
SAFETY_USDT_PER_HOUR = Decimal(os.getenv("SAFETY_USDT_PER_HOUR", str(MAX_DEAL_AMOUNT * 20)))
SAFETY_USDT_PER_DAY = Decimal(os.getenv("SAFETY_USDT_PER_DAY", str(MAX_DEAL_AMOUNT * 100)))

PAUSE_KEY = "money_pause"   # mark in system_state

# Thresholds grow with the platform: limit = max(minimum from the variables above,
# SAFETY_ADAPTIVE_FACTOR x the busiest hour / day over the last 7 days). Fixed limits would give false pauses every day
# as the platform grows; relative ones catch a spike ("3 times the usual peak"). 0 - disable.
SAFETY_ADAPTIVE_FACTOR = int(os.getenv("SAFETY_ADAPTIVE_FACTOR", "3"))
ADAPTIVE_DAYS = 7


def adaptive_limits(base: dict, rows: list[tuple[datetime, int]], now: datetime,
                    factor: int = SAFETY_ADAPTIVE_FACTOR) -> dict:
    """Pure function (tests): rows - (when sent, how many USDT in min. units) over past days. The peak is computed
    over past hours and days (the current ones are excluded - otherwise a spike would raise its own threshold)."""
    if factor <= 0:
        return base
    hour_start = now.replace(minute=0, second=0, microsecond=0)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    since = now - timedelta(days=ADAPTIVE_DAYS)
    hours: dict[datetime, list[int]] = {}
    days: dict[datetime, list[int]] = {}
    for sent_at, units in rows:
        if sent_at < since:
            continue
        if sent_at < hour_start:
            b = hours.setdefault(sent_at.replace(minute=0, second=0, microsecond=0), [0, 0])
            b[0] += 1; b[1] += units
        if sent_at < day_start:
            b = days.setdefault(sent_at.replace(hour=0, minute=0, second=0, microsecond=0), [0, 0])
            b[0] += 1; b[1] += units
    out = {}
    for window, buckets in (("hour", hours), ("day", days)):
        peak_count = max((b[0] for b in buckets.values()), default=0)
        peak_units = max((b[1] for b in buckets.values()), default=0)
        out[window] = {"count": max(base[window]["count"], factor * peak_count),
                       "units": max(base[window]["units"], factor * peak_units)}
    return out


async def effective_limits(db: AsyncSession, now: datetime | None = None) -> dict:
    """Effective circuit breaker limits, taking the usual 7-day load into account."""
    now = now or datetime.utcnow()
    rows = (await db.execute(select(ChainOperation.sent_at, ChainOperation.params).where(
        ChainOperation.kind.in_(USDT_OUT_OPS), ChainOperation.attempts > 0, ChainOperation.status != OP_SKIPPED,
        ChainOperation.sent_at >= now - timedelta(days=ADAPTIVE_DAYS)))).all()
    return adaptive_limits(default_limits(), [(s, op_units(p)) for s, p in rows if s], now)


def default_limits() -> dict:
    """Limits in counts and minimal USDT units (integers - no float)."""
    return {
        "hour": {"count": SAFETY_OPS_PER_HOUR, "units": int(SAFETY_USDT_PER_HOUR * USDT_UNITS)},
        "day": {"count": SAFETY_OPS_PER_DAY, "units": int(SAFETY_USDT_PER_DAY * USDT_UNITS)},
    }


def config_problems() -> list[str]:
    """For the startup check (SEC-12): an hourly sum limit below one deal - payouts would never go through."""
    if SAFETY_USDT_PER_HOUR < MAX_DEAL_AMOUNT:
        return [f"SAFETY_USDT_PER_HOUR={SAFETY_USDT_PER_HOUR} is less than MAX_DEAL_AMOUNT={MAX_DEAL_AMOUNT}: "
                "a payout of a maximum-amount deal would always trigger the pause"]
    return []


def fmt_units(units: int) -> str:
    return format((Decimal(units) / USDT_UNITS).normalize(), "f")


def op_units(params: dict | None) -> int:
    """How many USDT (min. units) an operation moves out: the worker writes params.usdt before the first send;
    older operations have params.amount (ReturnToCustomer, retries)."""
    p = params or {}
    return int(p.get("usdt") or p.get("amount") or 0)


def find_breach(usage: dict, units: int, limits: dict | None = None) -> dict | None:
    """Pure function (tests): whether an operation of `units` would exceed the limits if sent now.
    usage = {"hour": {"count", "units"}, "day": {...}} - already sent within the window. None - allowed."""
    limits = limits or default_limits()
    for window in ("hour", "day"):
        count = usage[window]["count"] + 1
        if count > limits[window]["count"]:
            return {"window": window, "what": "count", "value": str(count), "limit": str(limits[window]["count"])}
        total = usage[window]["units"] + units
        if total > limits[window]["units"]:
            return {"window": window, "what": "usdt", "value": fmt_units(total),
                    "limit": fmt_units(limits[window]["units"])}
    return None


def window_starts(now: datetime, resumed_at: datetime | None) -> dict[str, datetime]:
    """Start of the "hour" and "day" windows; after the pause is lifted the count starts over."""
    starts = {"hour": now - timedelta(hours=1), "day": now - timedelta(days=1)}
    if resumed_at:
        starts = {k: max(v, resumed_at) for k, v in starts.items()}
    return starts


def _parse(at: str | None) -> datetime | None:
    return datetime.fromisoformat(at) if at else None


async def get_pause(db: AsyncSession) -> dict:
    """{"on": bool, "reason": "owner" | "limit", "by", "at", "note", "breach", "resumed_at"}."""
    return dict(await get_state(db, PAUSE_KEY) or {"on": False})


async def set_pause(db: AsyncSession, *, on: bool, reason: str, by: str | None, note: str | None,
                    breach: dict | None = None) -> dict:
    """Turn the pause on/off (the caller commits). On lifting, resumed_at is recorded - the circuit breaker counts from it."""
    old = await get_pause(db)
    now = datetime.utcnow().isoformat()
    value = {"on": on, "reason": reason, "by": by, "at": now, "note": note, "breach": breach,
             "resumed_at": old.get("resumed_at") if on else now}
    await set_state(db, PAUSE_KEY, value)
    return value


async def window_usage(db: AsyncSession, now: datetime, resumed_at: datetime | None,
                       exclude_op_id: int | None = None) -> dict:
    """How many USDT payouts/refunds have already been sent in the "hour" and "day" windows (a retry of one operation
    counts once; failed ones count - the money may have gone out). The operation being checked is not counted."""
    starts = window_starts(now, resumed_at)
    stmt = select(ChainOperation.id, ChainOperation.params, ChainOperation.sent_at).where(
        ChainOperation.kind.in_(USDT_OUT_OPS), ChainOperation.attempts > 0, ChainOperation.status != OP_SKIPPED,
        ChainOperation.sent_at >= starts["day"])
    usage = {"hour": {"count": 0, "units": 0}, "day": {"count": 0, "units": 0}}
    for op_id, params, sent_at in (await db.execute(stmt)).all():
        if op_id == exclude_op_id:
            continue
        units = op_units(params)
        for window, start in starts.items():
            if sent_at >= start:
                usage[window]["count"] += 1
                usage[window]["units"] += units
    return usage


async def gate(db: AsyncSession, *, op_id: int, deal_id: str | None, kind: str, units: int,
               now: datetime | None = None) -> tuple[str | None, dict | None]:
    """Worker check right before sending. (None, None) - allowed; ("paused", None) - paused;
    ("limit", breach) - the circuit breaker tripped: the pause is turned on right here, the incident is opened. The caller commits."""
    if kind not in PAUSE_OPS:
        return None, None
    pause = await get_pause(db)
    if pause.get("on"):
        return "paused", None
    if kind not in USDT_OUT_OPS:
        return None, None
    now = now or datetime.utcnow()
    usage = await window_usage(db, now, _parse(pause.get("resumed_at")), exclude_op_id=op_id)
    breach = find_breach(usage, units, await effective_limits(db, now))
    if breach is None:
        return None, None
    details = {**breach, "op_id": op_id, "op_kind": kind, "op_usdt": fmt_units(units)}
    await set_pause(db, on=True, reason="limit", by=None, note=None, breach={**details, "deal_id": deal_id})
    await raise_incident(db, "safety_limit", None, {**details, "deal_id": deal_id})
    return "limit", breach


# "Trust and payout review" (app/trust.py): the payout waits for a dispatcher or owner to confirm - params.review
# = "required". The queue skips such an operation (it does not block the others); after confirmation - "approved".
REVIEW_HELD = and_(ChainOperation.kind == OP_RELEASE,
                   func.coalesce(ChainOperation.params["review"].as_string(), "") == "required")


def runnable(paused: bool, now: datetime, resend_grace: int):
    """Condition for the worker queue: during a pause, do not take PAUSE_OPS operations that would have to be sent
    (not sent yet or sent long ago). Recently sent ones are taken: they only need to be checked against the escrow.
    Payouts under human review are never taken (until confirmed)."""
    active = and_(ChainOperation.status.in_(OP_ACTIVE), not_(REVIEW_HELD))
    if not paused:
        return active
    would_send = or_(ChainOperation.status == OP_PENDING, ChainOperation.sent_at.is_(None),
                     ChainOperation.sent_at < now - timedelta(seconds=resend_grace))
    return and_(active, not_(and_(ChainOperation.kind.in_(PAUSE_OPS), would_send)))


async def waiting_count(db: AsyncSession) -> int:
    """How many PAUSE_OPS operations are waiting in the queue (for the pause card)."""
    return (await db.execute(select(func.count()).select_from(ChainOperation).where(
        ChainOperation.kind.in_(PAUSE_OPS), ChainOperation.status.in_(OP_ACTIVE)))).scalar_one()


async def usage_view(db: AsyncSession, now: datetime | None = None) -> dict:
    """Limit usage for Control: how many out of how many per hour and per day (since the pause was lifted)."""
    now = now or datetime.utcnow()
    pause = await get_pause(db)
    usage = await window_usage(db, now, _parse(pause.get("resumed_at")))
    limits = await effective_limits(db, now)
    return {w: {"count": usage[w]["count"], "count_limit": limits[w]["count"],
                "usdt": fmt_units(usage[w]["units"]), "usdt_limit": fmt_units(limits[w]["units"])}
            for w in ("hour", "day")}

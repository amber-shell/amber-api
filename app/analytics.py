"""Business analytics: collects data that is not in other tables and cannot be reconstructed
afterwards. Everything else (users, deals, volumes, fees, disputes, sources) is computed from the database; TON
spent on gas - from the operator wallet history on the blockchain (it is stored there forever).

Online - open WebSocket connections (the app closes the connection in the background) + a sample every 5 minutes;
active per day/week/month - from visit marks. The analyst sees only aggregate numbers (no names, Telegram IDs or wallets).

- `mark_seen` - called from upsert_user (every app visit goes through /api/me): updates
  users.last_seen_at at most once per SEEN_EVERY and writes an activity_days row on the first visit of the day (UTC).
- `sample_online` - from the web API loop (every minute): every 5 minutes a metric_samples(kind='online') row.
  The peak between samples is kept in process memory (`note_online` on every connection); the web API is one process.
"""
from datetime import datetime, timedelta

from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models import ActivityDay, MetricSample

SEEN_EVERY = timedelta(minutes=5)
ONLINE_EVERY_MIN = 5

_peak = {"bucket": None, "users": 0}   # online peak in the current 5-minute window (in process memory)
MANAGER = None   # web API WebSocket connection manager (set by main.py) - for "online now" in the report


def current_online() -> tuple[int, int]:
    return online_now(MANAGER) if MANAGER is not None else (0, 0)


def seen_update(last_seen: datetime | None, now: datetime) -> tuple[bool, bool]:
    """Pure function (tests): (update last_seen_at?, record "seen today"?)."""
    if last_seen is None:
        return True, True
    new_day = last_seen.date() != now.date()
    return new_day or now - last_seen >= SEEN_EVERY, new_day


async def mark_seen(db, user, now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    update, new_day = seen_update(user.last_seen_at, now)
    if not update:
        return
    user.last_seen_at = now
    if new_day:
        await db.execute(pg_insert(ActivityDay).values(day=now.date(), telegram_id=user.telegram_id)
                         .on_conflict_do_nothing())
    await db.flush()


def online_bucket(now: datetime) -> datetime:
    """Start of the 5-minute window: 12:07:31 -> 12:05:00."""
    return now.replace(minute=now.minute - now.minute % ONLINE_EVERY_MIN, second=0, microsecond=0)


def online_now(manager) -> tuple[int, int]:
    """(people, connections) right now."""
    conns = manager.active_connections
    return len(conns), sum(len(s) for s in conns.values())


def note_online(manager, now: datetime | None = None) -> None:
    bucket = online_bucket(now or datetime.utcnow())
    users, _ = online_now(manager)
    if _peak["bucket"] != bucket:
        _peak["bucket"], _peak["users"] = bucket, users
    else:
        _peak["users"] = max(_peak["users"], users)


async def sample_online(session_maker, manager, now: datetime | None = None) -> bool:
    """Record a sample for the past 5-minute window (sample time = start of the current window). True - a new one was written."""
    now = now or datetime.utcnow()
    bucket = online_bucket(now)
    users, connections = online_now(manager)
    # peak during the 5 minutes BEFORE the sample (the window that just ended); not less than the current number
    prev = bucket - timedelta(minutes=ONLINE_EVERY_MIN)
    peak = max(users, _peak["users"] if _peak["bucket"] == prev else 0)
    async with session_maker() as db:
        result = await db.execute(pg_insert(MetricSample).values(
            kind="online", at=bucket, value=users, extra={"connections": connections, "peak": peak},
        ).on_conflict_do_nothing(index_elements=["kind", "at"]))
        await db.commit()
    if result.rowcount:   # the new window starts from the current number (and from those who already connected in it)
        _peak["users"] = max(users, _peak["users"]) if _peak["bucket"] == bucket else users
        _peak["bucket"] = bucket
    return bool(result.rowcount)

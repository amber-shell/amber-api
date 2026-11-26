"""OPS-04: "I am alive" marks and a check that all services work. Without them a crashed worker (payouts do not go out)
or watcher (deposits are not noticed) would stay silent until a user complains.

  - Each service (backend - web API, worker - operator worker, watcher - watcher) writes a mark to system_state
    (`heartbeat_<service>`) at least once every BEAT_EVERY seconds.
  - The web API (timeouts loop, every minute) checks the worker and the watcher, the watcher checks the web API.
    A mark older than HEARTBEAT_STALE_MINUTES (default 5) -> critical urgent incident `<service>_silent` in Control
    and an urgent message to dispatchers; the mark is fresh again -> the incident closes itself.
  - If all services go down at once (or the whole machine), nobody can report it - for that there is the public
    `GET /api/health` (503 if something is silent) and an EXTERNAL monitor (UptimeRobot, Healthchecks.io etc.) that
    checks it every few minutes and alerts the owner through its own channel (email / own bot), independent of our bot.
"""
import os
import time
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.incidents import get_state, raise_incident, resolve_open, set_state

SERVICES = ("backend", "worker", "watcher")
BEAT_EVERY = 30   # sec: how often to write the mark
STALE = timedelta(minutes=int(os.getenv("HEARTBEAT_STALE_MINUTES", "5")))
STARTED_AT = datetime.utcnow()   # while the checker itself has just started, missing marks are not an alarm

_last_beat: dict[str, float] = {}


async def beat(session_factory, service: str) -> None:
    """Write the mark (at most once per BEAT_EVERY sec). A database error must not crash the service - log only."""
    now = time.monotonic()
    if now - _last_beat.get(service, -BEAT_EVERY) < BEAT_EVERY:
        return
    try:
        async with session_factory() as db:
            await set_state(db, f"heartbeat_{service}", {"at": datetime.utcnow().isoformat(), "pid": os.getpid()})
            await db.commit()
        _last_beat[service] = now
    except Exception as e:
        print(f"[HEARTBEAT] {service}: could not write the mark: {type(e).__name__}: {e}")


async def last_seen(db: AsyncSession, service: str) -> datetime | None:
    value = await get_state(db, f"heartbeat_{service}")
    return datetime.fromisoformat(value["at"]) if value and value.get("at") else None


def is_stale(seen: datetime | None, now: datetime, started_at: datetime | None = None) -> bool:
    """Pure function (tests). No mark at all - an alarm only if the checker itself has been running longer than STALE
    (otherwise starting all services at once would give a false alarm)."""
    if seen is None:
        return now - (started_at or STARTED_AT) > STALE
    return now - seen > STALE


async def check(session_factory, services: tuple[str, ...], now: datetime | None = None) -> list[str]:
    """Check services: silent - incident (a new one - urgent message), alive again - resolve. Returns the silent ones."""
    from app.incidents import notify_urgent
    now = now or datetime.utcnow()
    silent, new = [], []
    async with session_factory() as db:
        for service in services:
            seen = await last_seen(db, service)
            kind = f"{service}_silent"
            if is_stale(seen, now):
                silent.append(service)
                minutes = int((now - seen).total_seconds() // 60) if seen else None
                _, created = await raise_incident(db, kind, None, {
                    "service": service, "last_seen": seen.isoformat() + "Z" if seen else None, "silent_minutes": minutes})
                if created:
                    new.append(kind)
            else:
                await resolve_open(db, kind, None, f"Service {service} is reporting again.")
        await db.commit()
    for kind in new:
        print(f"[HEARTBEAT] ALARM: {kind}")
        await notify_urgent(session_factory, kind)
    return silent


# ---------------------------------------------------------------------------------------------------------------
# OPS-02: database backups (backup service, tools/backup/backup.sh) write backup_last_ok / backup_last_try to system_state.
# No fresh copy for longer than 2 x BACKUP_EVERY_HOURS + 1 h -> critical incident backup_stale (urgent message);
# a copy was made but did not reach the cloud -> backup_offsite_failed (warning). On prod (ENV != dev) backups are
# required: if the service has never reported within an hour of the web API running - backup_stale too ("not set up").
# On dev backups are optional: an alarm only if the service was running and stopped.
ENV = os.getenv("ENV", "prod")
BACKUP_GRACE = timedelta(hours=1)


def _at(value: dict | None) -> datetime | None:
    return datetime.fromisoformat(value["at"]) if value and value.get("at") else None


def backup_problem(last_ok: dict | None, last_try: dict | None, now: datetime, required: bool,
                   started_at: datetime | None = None) -> str | None:
    """Pure function (tests): None - all good, otherwise a problem code: never / stale."""
    every = timedelta(hours=float((last_try or last_ok or {}).get("every_hours") or 6))
    ok_at = _at(last_ok)
    if ok_at is None:
        if last_try is None:
            # the service has never reported
            return "never" if required and now - (started_at or STARTED_AT) > BACKUP_GRACE else None
        # it tries but has never succeeded - alarm once the first copy deadline has passed
        return "stale" if now - (started_at or STARTED_AT) > every + BACKUP_GRACE else None
    return "stale" if now - ok_at > 2 * every + BACKUP_GRACE else None


async def check_backup(session_factory, now: datetime | None = None) -> str | None:
    from app.incidents import notify_urgent
    now = now or datetime.utcnow()
    new = False
    async with session_factory() as db:
        last_ok = await get_state(db, "backup_last_ok")
        last_try = await get_state(db, "backup_last_try")
        problem = backup_problem(last_ok, last_try, now, required=ENV != "dev")
        if problem:
            _, new = await raise_incident(db, "backup_stale", None, {
                "problem": problem, "last_ok_at": (last_ok or {}).get("at"), "last_try_at": (last_try or {}).get("at"),
                "error": (last_try or {}).get("error") or None, "every_hours": (last_try or last_ok or {}).get("every_hours")})
        else:
            await resolve_open(db, "backup_stale", None, "A fresh database copy exists again.")
        if last_try and last_try.get("ok") and last_try.get("offsite") == "failed":
            await raise_incident(db, "backup_offsite_failed", None, {
                "last_try_at": last_try.get("at"), "offsite_error": last_try.get("offsite_error") or None})
        elif last_try and last_try.get("ok"):
            await resolve_open(db, "backup_offsite_failed", None, "Copies are being uploaded to the cloud again.")
        await db.commit()
    if new:
        print(f"[BACKUP] ALARM: backup_stale ({problem})")
        await notify_urgent(session_factory, "backup_stale")
    return problem


async def backup_health(db: AsyncSession, now: datetime | None = None) -> dict:
    """For /api/health: age of the last copy (minutes) and where it was sent. Does not affect the overall ok."""
    now = now or datetime.utcnow()
    last_ok = await get_state(db, "backup_last_ok")
    ok_at = _at(last_ok)
    return {"age_minutes": int((now - ok_at).total_seconds() // 60) if ok_at else None,
            "offsite": (last_ok or {}).get("offsite")}


async def health(db: AsyncSession, now: datetime | None = None) -> dict:
    """For /api/health: age of service marks in seconds and the overall result."""
    now = now or datetime.utcnow()
    services = {}
    for service in SERVICES:
        seen = await last_seen(db, service)
        services[service] = {"age_seconds": int((now - seen).total_seconds()) if seen else None,
                             "ok": not is_stale(seen, now)}
    return {"ok": all(s["ok"] for s in services.values()), "services": services, "backup": await backup_health(db, now)}

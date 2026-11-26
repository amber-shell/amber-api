"""Control incidents.

Each problem is one row with a status; if it recurs, the counter grows and no new row is created. There is no bot
message per problem: a daily digest, and immediately - only for the most urgent ones.

Writers: the watcher, the worker (failed operations), the web API timeouts loop (dispute emergency deadline).
All functions take an open session; the caller commits (together with the other changes).
"""
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Incident, SystemState
from app.bot_texts import Msg
from app.notifications import send_bot_message

SEV_CRITICAL, SEV_WARNING, SEV_INFO = "critical", "warning", "info"
STATUS_OPEN, STATUS_RESOLVED = "open", "resolved"

# Incident kinds: severity and whether to notify immediately (the rest - in the daily digest)
KINDS = {
    # A human is needed
    "funds_after_release": (SEV_CRITICAL, False),   # the escrow has paid out, but there is money in the USDT wallet again - whose, unknown
    "status_mismatch": (SEV_CRITICAL, False),       # status in the database != escrow state (e.g. an emergency refund fired)
    "amount_mismatch": (SEV_CRITICAL, False),       # amount in the database != amount in the escrow
    "escrow_missing": (SEV_CRITICAL, False),        # the deal is past the deposit, but the escrow is not on the network
    "operation_failed": (SEV_CRITICAL, False),      # a worker operation failed after 3 attempts
    "emergency_low": (SEV_CRITICAL, True),          # less than 7 days left until the emergency deadline of a disputed deal
    # (v3, SEC-14) the deal deadlines went past the emergency deadline cap (original + one year): the escrow will not move
    # the deadline - the deal must be closed before the cap, otherwise the emergency exit fires after it (money to the customer)
    "emergency_cap_reached": (SEV_WARNING, False),
    # "Trust and payout review" (app/trust.py): the executor payout waits for a dispatcher or owner to confirm
    "payout_review": (SEV_WARNING, True),
    "operator_low_balance": (SEV_CRITICAL, True),   # the operator wallet is running out of GRAM for gas
    "operator_balance_forecast": (SEV_WARNING, False),  # TON reserve for less than OPERATOR_FORECAST_DAYS days
    "deploy_daily_limit": (SEV_CRITICAL, True),     # SEC-04: more escrows per day than DEPLOYS_PER_DAY - new "Accepted" are blocked
    "safety_limit": (SEV_CRITICAL, True),           # SEC-02: the worker circuit breaker tripped - payouts are paused
    "backend_silent": (SEV_CRITICAL, True),         # OPS-04: the web API is not writing "I am alive"
    "worker_silent": (SEV_CRITICAL, True),          # OPS-04: the worker is silent - payouts and deploys are not going out
    "watcher_silent": (SEV_CRITICAL, True),         # OPS-04: the watcher is silent - deposits are not noticed
    "backup_stale": (SEV_CRITICAL, True),           # OPS-02: no fresh database copy (the backup service is not working)
    "backup_offsite_failed": (SEV_WARNING, False),  # OPS-02: a copy was made but did not reach the cloud
    "emergency_moved": (SEV_CRITICAL, True),     # OPS-04: the escrow emergency deadline was moved by someone other than the platform (stolen key?)
    # SEC-15 (app/aml_flow.py): a party's wallet, a deposit sender or the executor before payout
    "aml_red": (SEV_CRITICAL, True),       # scam address / from our blocklist / sanctions
    "aml_yellow": (SEV_WARNING, False),    # money from a scammer in the history, a new wallet with a large amount
    "aml_unavailable": (SEV_WARNING, False),   # TonAPI is not responding - checks are postponed (closes itself)
    # LEG-03 (app/prohibited.py): suspicious words in the deal terms - a human reviews
    "prohibited_words": (SEV_WARNING, False),
    "prohibited_words_severe": (SEV_CRITICAL, True),   # children, sexual services, terrorism
    # The system handled it - recorded already closed (Control shows what was done without people)
    "silent_deposit_confirmed": (SEV_INFO, False),  # deposit without a notification: exactly the required amount -> ConfirmDeposit
    "wrong_amount_returned": (SEV_WARNING, False),  # deposit without a notification, wrong amount -> returned to the customer
    "late_deposit_returned": (SEV_WARNING, False),  # money in a cancelled/refunded escrow -> returned to the customer
    "transfer_retried": (SEV_WARNING, False),       # a transfer from the escrow failed (flag) -> RetryTransfer
    # Staff actions - a record in the Control log, closed immediately (who and why)
    "pause_on": (SEV_WARNING, False),               # SEC-02: payout pause turned on
    "pause_off": (SEV_INFO, False),                 # SEC-02: payout pause turned off
}

URGENT_EVERY = timedelta(hours=1)   # urgent messages - at most once an hour in total
DIGEST_HOUR_UTC = 9                 # daily digest - after 09:00 UTC
CONTROL_BUTTON = ("open_control", "control")   # (caption key in bot_texts.BUTTONS, startapp)


def _now() -> datetime:
    return datetime.utcnow()


async def raise_incident(db: AsyncSession, kind: str, deal_id: str | None = None,
                         details: dict | None = None) -> tuple[Incident, bool]:
    """Open an incident or record that the problem was seen again. Returns (incident, created_new)."""
    severity, _ = KINDS[kind]
    stmt = select(Incident).where(Incident.kind == kind, Incident.status == STATUS_OPEN).with_for_update()
    stmt = stmt.where(Incident.deal_id == deal_id) if deal_id else stmt.where(Incident.deal_id.is_(None))
    existing = (await db.execute(stmt)).scalars().first()
    now = _now()
    if existing is not None:
        existing.last_seen_at = now
        existing.seen_count += 1
        if details:
            existing.details = {**(existing.details or {}), **details}
        return existing, False
    incident = Incident(deal_id=deal_id, kind=kind, severity=severity, status=STATUS_OPEN, details=details or {},
                        first_seen_at=now, last_seen_at=now, seen_count=1)
    db.add(incident)
    await db.flush()
    return incident, True


def record_auto(db: AsyncSession, kind: str, deal_id: str | None, details: dict, note: str) -> Incident:
    """A record of what the system did itself: closed immediately, resolved_by = None."""
    severity, _ = KINDS[kind]
    now = _now()
    incident = Incident(deal_id=deal_id, kind=kind, severity=severity, status=STATUS_RESOLVED, auto=True,
                        details=details, first_seen_at=now, last_seen_at=now, seen_count=1,
                        resolved_at=now, resolved_by=None, resolution_note=note)
    db.add(incident)
    return incident


def record_staff_action(db: AsyncSession, kind: str, details: dict, by: str, note: str) -> Incident:
    """A record of a staff action (e.g. the pause): closed immediately, resolved_by - who did it, note - why."""
    severity, _ = KINDS[kind]
    now = _now()
    incident = Incident(deal_id=None, kind=kind, severity=severity, status=STATUS_RESOLVED, auto=False,
                        details=details, first_seen_at=now, last_seen_at=now, seen_count=1,
                        resolved_at=now, resolved_by=by, resolution_note=note)
    db.add(incident)
    return incident


async def resolve_incident(db: AsyncSession, incident_id: int, by: str | None, note: str) -> Incident | None:
    """Resolve (by = None - resolved by the system: the condition disappeared or the owner's operation completed)."""
    incident = await db.get(Incident, incident_id, with_for_update=True)
    if incident is None or incident.status != STATUS_OPEN:
        return None
    incident.status = STATUS_RESOLVED
    incident.resolved_at = _now()
    incident.resolved_by = by
    incident.resolution_note = note
    return incident


async def resolve_open(db: AsyncSession, kind: str, deal_id: str | None, note: str) -> bool:
    """Resolve the open incident of kind (if any) - the condition disappeared."""
    stmt = select(Incident.id).where(Incident.kind == kind, Incident.status == STATUS_OPEN)
    stmt = stmt.where(Incident.deal_id == deal_id) if deal_id else stmt.where(Incident.deal_id.is_(None))
    incident_id = (await db.execute(stmt)).scalars().first()
    if incident_id is None:
        return False
    await resolve_incident(db, incident_id, None, note)
    return True


def is_urgent(kind: str) -> bool:
    return KINDS[kind][1]


# ---------------------------------------------------------------------------------------------------------------
# Service marks and messages to staff

async def get_state(db: AsyncSession, key: str) -> dict | None:
    row = await db.get(SystemState, key)
    return row.value if row else None


async def set_state(db: AsyncSession, key: str, value: dict) -> None:
    row = await db.get(SystemState, key, with_for_update=True)
    if row is None:
        db.add(SystemState(key=key, value=value, updated_at=_now()))
    else:
        row.value = value
        row.updated_at = _now()


async def urgent_allowed(db: AsyncSession) -> bool:
    """Whether an urgent message may be sent right now (at most once an hour in total). If yes - sets the mark."""
    last = await get_state(db, "urgent_notified_at")
    now = _now()
    if last and datetime.fromisoformat(last["at"]) > now - URGENT_EVERY:
        return False
    await set_state(db, "urgent_notified_at", {"at": now.isoformat()})
    return True


async def notify_staff(user_ids: list[str], text_: "Msg | str") -> None:
    for uid in dict.fromkeys(user_ids):   # no duplicates, order preserved
        if uid:
            await send_bot_message(uid, text_, None, start=CONTROL_BUTTON)


# Urgent messages to dispatchers: keys in app/bot_texts.py
URGENT_TEXT = {"emergency_low": "ctl.urgent_emergency_low", "operator_low_balance": "ctl.urgent_operator_low_balance",
               "deploy_daily_limit": "ctl.urgent_deploy_daily_limit", "safety_limit": "ctl.urgent_safety_limit",
               "backend_silent": "ctl.urgent_backend_silent", "worker_silent": "ctl.urgent_worker_silent",
               "watcher_silent": "ctl.urgent_watcher_silent", "emergency_moved": "ctl.urgent_emergency_moved",
               "payout_review": "ctl.urgent_payout_review", "aml_red": "ctl.urgent_aml_red",
               "prohibited_words_severe": "ctl.urgent_prohibited_words_severe",
               "backup_stale": "ctl.urgent_backup_stale"}


async def notify_urgent(session_factory, kind: str) -> None:
    """Urgent message to all dispatchers (the owner is a dispatcher too) about a new urgent incident.
    At most once an hour in total: the rest is visible in Control and in the daily digest."""
    from app.staff import ROLE_DISPATCHER, staff_ids   # imported here to avoid a dependency at module import time
    async with session_factory() as db:
        if not await urgent_allowed(db):
            await db.rollback()
            return
        ids = await staff_ids(db, ROLE_DISPATCHER)
        await db.commit()
    await notify_staff(ids, Msg(URGENT_TEXT[kind]))


async def digest_due(db: AsyncSession, now: datetime | None = None) -> dict | None:
    """Whether it is time to send the daily digest. If yes - counters for the text and the "sent today" mark (the caller
    commits). The digest is sent only if there are open incidents."""
    now = now or _now()
    if now.hour < DIGEST_HOUR_UTC:
        return None
    last = await get_state(db, "digest_sent")
    if last and last.get("date") == now.date().isoformat():
        return None
    since = datetime.fromisoformat(last["at"]) if last and last.get("at") else now - timedelta(days=1)
    open_total = (await db.execute(
        select(func.count()).select_from(Incident).where(Incident.status == STATUS_OPEN))).scalar_one()
    await set_state(db, "digest_sent", {"date": now.date().isoformat(), "at": now.isoformat()})
    if open_total == 0:
        return None
    new = (await db.execute(select(func.count()).select_from(Incident).where(
        Incident.status == STATUS_OPEN, Incident.first_seen_at > since))).scalar_one()
    critical = (await db.execute(select(func.count()).select_from(Incident).where(
        Incident.status == STATUS_OPEN, Incident.severity == SEV_CRITICAL))).scalar_one()
    unassigned = (await db.execute(select(func.count()).select_from(Incident).where(
        Incident.status == STATUS_OPEN, Incident.assignee_id.is_(None)))).scalar_one()
    auto = (await db.execute(select(func.count()).select_from(Incident).where(
        Incident.auto.is_(True), Incident.first_seen_at > since))).scalar_one()
    return {"open": open_total, "new": new, "critical": critical, "unassigned": unassigned, "auto": auto}


def digest_text(c: dict) -> Msg:
    return Msg("ctl.digest_auto" if c["auto"] else "ctl.digest", **c)

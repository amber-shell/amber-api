"""Deal changes shared by the web API and the operator worker."""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Deal, DealEvent


def system_transition(db: AsyncSession, deal: Deal, action: str, to_status: str,
                      details: dict | None = None):
    """A transition initiated by the system (actor_id=None). The caller commits."""
    prev = deal.status
    deal.status = to_status
    deal.status_changed_at = datetime.utcnow()
    db.add(DealEvent(deal_id=deal.id, actor_id=None, actor_role="system", action=action,
                     from_status=prev, to_status=to_status, details=details))


def system_event(db: AsyncSession, deal: Deal, action: str, details: dict | None = None):
    """A system event in the log WITHOUT a status change (e.g. "escrow created")."""
    db.add(DealEvent(deal_id=deal.id, actor_id=None, actor_role="system", action=action,
                     from_status=deal.status, to_status=deal.status, details=details))


async def load_deal_locked(db: AsyncSession, deal_id: str) -> Deal | None:
    """The deal with its row locked until commit/rollback (None if missing)."""
    stmt = (
        select(Deal)
        .options(selectinload(Deal.customer), selectinload(Deal.executor))
        .where(Deal.id == deal_id)
        .with_for_update()
    )
    return (await db.execute(stmt)).scalar_one_or_none()


# ---------------------------------------------------------------------------------------------------------------
# Work deadline: counts from "Funded", reminders 3 days before, 1 day before and when it expires

# Deposit deadlines (shared by the web API and the escrow emergency deadline calculation)
DEPOSIT_TTL = timedelta(hours=12)       # deposit deadline after accept
DEPOSIT_GRACE = timedelta(minutes=15)   # margin: a payment may have been sent but not yet confirmed

WORK_STAGE_NONE, WORK_STAGE_3D, WORK_STAGE_1D, WORK_STAGE_EXPIRED = 0, 1, 2, 3
# Statuses in which the work deadline runs (after submission the review deadline replaces it)
WORK_CLOCK_STATUSES = ("funded", "in_progress")


def reminder_stage(deadline: datetime, now: datetime) -> int:
    """Which reminder is "due" now: 3 - deadline passed, 2 - less than a day, 1 - less than 3 days, 0 - too early."""
    left = deadline - now
    if left <= timedelta(0):
        return WORK_STAGE_EXPIRED
    if left <= timedelta(days=1):
        return WORK_STAGE_1D
    if left <= timedelta(days=3):
        return WORK_STAGE_3D
    return WORK_STAGE_NONE


# Start deadline: the executor presses "Start" within 24 h after
# "Funded" (reminder 6 h before the end). If not - the customer gets a "Refund - the executor
# did not start" button (immediate refund, no dispute); there is no automatic refund.
START_TTL = timedelta(hours=24)
START_REMIND_BEFORE = timedelta(hours=6)
START_STAGE_NONE, START_STAGE_REMINDED, START_STAGE_EXPIRED = 0, 1, 2


def start_work_clock(deal: Deal, now: datetime) -> None:
    """"Funded": work deadline = now + work_days; start deadline = now + 24 h.

    Reminders already "due" at the start are treated as sent: with a 1-day deadline a "less than a day"
    message right after "you can start" is redundant (the deadlines are visible in the deal anyway)."""
    deal.work_deadline = now + timedelta(days=deal.work_days)
    deal.work_reminder_stage = reminder_stage(deal.work_deadline, now)
    deal.start_deadline = now + START_TTL
    deal.start_reminder_stage = START_STAGE_NONE


def start_stage(deadline: datetime, now: datetime) -> int:
    """Which start-deadline message is due now: 2 - deadline passed, 1 - <= 6 h left, 0 - too early."""
    if deadline <= now:
        return START_STAGE_EXPIRED
    if deadline - now <= START_REMIND_BEFORE:
        return START_STAGE_REMINDED
    return START_STAGE_NONE


def extend_work_deadline(deal: Deal, days: int, now: datetime) -> datetime:
    """Extend the work deadline by days. If the deadline has already passed - count from "now"
    (a customer extending an overdue deal "by 3 days" expects 3 days, not 3 days from the old date)."""
    base = max(deal.work_deadline or now, now)
    deal.work_deadline = base + timedelta(days=days)
    # No reminder right after an extension; the next stages fire at their own time
    deal.work_reminder_stage = reminder_stage(deal.work_deadline, now)
    return deal.work_deadline

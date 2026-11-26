"""GROW-05 "Deal passport": facts about a person computed from the deal log.

Why: the executor puts the link in their profile and portfolio ("12 deals - 100 % on time - 0 disputes") - advertising
themselves and AmberShell along the way; the customer sees the executor's history before "Accept". There are no ratings
or reviews - only what the log recorded (they cannot be faked: the server writes events from actions in the deal).

Rules:
  - the passport is HIDDEN by default, the person enables it in Profile; hidden - the link
    shows nothing, and deal cards have no passport;
  - no amounts: USDT volume is not shown (it reveals income and attracts scammers);
  - visible on the public page (Mini App and a regular browser) and as a short line in the deal card for the other party.

What is counted (only deals where money went through an escrow):
  completed       - completed deals (payout to the executor); separately as executor and as customer;
  counterparties  - with how many DIFFERENT people these deals were (protection against "inflation" with a friend:
                    20 deals with one person show as "20 deals - with 1 person");
  on_time         - share of the executor's completed deals delivered before the work deadline (last submission <=
                    deadline; extensions the customer agreed to fairly move the deadline);
  refunded_as_executor - deals where money returned to the customer after the deposit (the executor withdrew, did not
                    start, did not deliver on time, lost a dispute);
  disputes / disputes_lost / disputes_open - disputes where the person was a party, of which decided against them, and ongoing;
  member_since    - when they first opened AmberShell.
No weighting against "inflation" (repeated deals of one pair weigh less, etc.) here - that is the future "Smart rating".
Facts are cached for 60 sec: the deal card is reread on every socket event.
"""
import re
import secrets
import time
from datetime import datetime

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Deal, DealEvent, User

CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")   # link code (token_urlsafe), checked before querying the database
CACHE_TTL = 60   # sec
_cache: dict[str, tuple[float, dict]] = {}


def on_time_pct(on_time: int, base: int) -> int | None:
    """Percentage, rounded DOWN (99.6 % is 99 %, not "100 %"). No deals - None."""
    return None if base <= 0 else (on_time * 100) // base


def lost_side(action: str) -> str | None:
    """Arbiter decision -> which side lost the dispute."""
    return {"resolve_release": "customer", "resolve_refund": "executor"}.get(action)


async def compute_facts(db: AsyncSession, user: User) -> dict:
    uid = user.telegram_id
    party = or_(Deal.customer_id == uid, Deal.executor_id == uid)

    # 1. Completed deals (status completed only happens after a payout from the escrow)
    rows = (await db.execute(select(Deal.id, Deal.customer_id, Deal.executor_id, Deal.work_deadline)
                             .where(Deal.status == "completed", party))).all()
    as_executor = [r for r in rows if r.executor_id == uid]
    as_customer = [r for r in rows if r.customer_id == uid]
    others = {(r.customer_id if r.executor_id == uid else r.executor_id) for r in rows}
    others.discard(None)

    # 2. Delivered on time: last work submission <= work deadline (old deals without a deadline are not counted)
    with_deadline = {r.id: r.work_deadline for r in as_executor if r.work_deadline}
    on_time = base = 0
    if with_deadline:
        last_submit = dict((await db.execute(
            select(DealEvent.deal_id, func.max(DealEvent.created_at))
            .where(DealEvent.action == "submit", DealEvent.deal_id.in_(list(with_deadline)))
            .group_by(DealEvent.deal_id))).all())
        for deal_id, deadline in with_deadline.items():
            if deal_id in last_submit:
                base += 1
                on_time += last_submit[deal_id] <= deadline

    # 3. Refunds to the customer after the deposit where the person is the executor. Only if the deal was "Funded"
    #    (the "money overtook the cancel" race also ends with a refund, but the executor did nothing in it).
    was_funded = exists().where(DealEvent.deal_id == Deal.id, DealEvent.to_status == "funded")
    refunded = (await db.execute(select(func.count()).select_from(Deal).where(
        Deal.status == "refunded", Deal.executor_id == uid, was_funded))).scalar_one()

    # 4. Disputes where the person is a party; lost ones - by the arbiter's decision
    disputes = (await db.execute(select(Deal.id, Deal.customer_id, Deal.status)
                                 .where(Deal.dispute_opened_at.is_not(None), party))).all()
    lost = 0
    if disputes:
        decisions = (await db.execute(select(DealEvent.deal_id, DealEvent.action).where(
            DealEvent.deal_id.in_([d.id for d in disputes]),
            DealEvent.action.in_(("resolve_release", "resolve_refund"))))).all()
        side = {d.id: ("customer" if d.customer_id == uid else "executor") for d in disputes}
        lost = sum(1 for deal_id, action in decisions if lost_side(action) == side.get(deal_id))
    open_disputes = sum(1 for d in disputes if d.status == "disputed")

    return {
        "completed": len(rows),
        "as_executor": len(as_executor),
        "as_customer": len(as_customer),
        "counterparties": len(others),
        "on_time_pct": on_time_pct(on_time, base),
        "on_time_base": base,
        "refunded_as_executor": refunded,
        "disputes": len(disputes),
        "disputes_lost": lost,
        "disputes_open": open_disputes,
        "member_since": user.created_at.date().isoformat() if user.created_at else None,
    }


async def facts_for(db: AsyncSession, user: User) -> dict:
    """Facts with a cache of CACHE_TTL seconds."""
    hit = _cache.get(user.telegram_id)
    now = time.monotonic()
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    facts = await compute_facts(db, user)
    _cache[user.telegram_id] = (now, facts)
    if len(_cache) > 5000:   # do not keep in memory forever
        for k, (ts, _) in list(_cache.items()):
            if now - ts >= CACHE_TTL:
                _cache.pop(k, None)
    return facts


def forget(telegram_id: str) -> None:
    _cache.pop(telegram_id, None)


async def new_passport_code(db: AsyncSession) -> str:
    for _ in range(5):
        code = secrets.token_urlsafe(9)   # 12 characters A-Z a-z 0-9 _ - (allowed in startapp)
        if (await db.execute(select(User.telegram_id).where(User.passport_code == code))).first() is None:
            return code
    raise RuntimeError("passport_code_collision")


def public_user(user: User) -> dict:
    """The passport owner - without Telegram ID and wallet (they chose to show the passport)."""
    return {"first_name": user.first_name, "username": user.username, "photo_url": user.photo_url}


async def passport_dto(db: AsyncSession, user: User | None) -> dict | None:
    """Short passport for the deal card: only if the owner enabled it."""
    if user is None or not user.passport_public or not user.passport_code:
        return None
    return {"code": user.passport_code, "facts": await facts_for(db, user)}


def mark_changed(user: User, public: bool) -> None:
    user.passport_public = public
    user.passport_changed_at = datetime.utcnow()
    forget(user.telegram_id)


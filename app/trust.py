"""Payout review: large and suspicious payouts to the executor wait for human confirmation.

The main risk this protects against is an attacker who compromised the server or the database making themselves the
executor in funded deals and paying out to themselves early (the contract sends money only to the executor, the
customer and the fee wallet - so the attack goes through "become the executor" and "press payout"). A second human look
at such payouts stops it.

Before the first payout send to the executor (release operation - after "Accept work", auto-approval or an arbiter
decision) the worker calls payout_review_reasons(). If there is at least one reason -> the payout does NOT go out,
Control gets a `payout_review` incident with the reasons, a dispatcher or the owner (not a deal participant) confirms.
Refunds to the customer are not delayed: they go to the customer's confirmed (ton_proof) wallet and cannot be stolen
this way. There are no automatic blocks - a human decides.

Signals (all thresholds are environment variables):
  amount        payout >= PAYOUT_REVIEW_USDT (default 1000)
  fast_cycle    work submitted <= FAST_CYCLE_MINUTES (10) after the deposit AND accepted <= 10 min after submission
  same_pair     >= PAIR_DEALS_7D (3) completed deals between the same people in 7 days, including this one
  new_busy      the executor account is < NEW_ACCOUNT_DAYS (7) days old and has >= NEW_ACCOUNT_FUNDED (3) funded
                open deals at once
  wallet_change the executor changed wallets < WALLET_CHANGE_HOURS (24) h before "Accept" (their earlier deals had
                another wallet; the first wallet connection is not a change)
  lost_disputes the executor lost >= LOST_DISPUTES (2) disputes (the arbiter decided for the customer)
  aml           (SEC-15, AML_MODE=enforce only) the AML check found red/yellow in the deal or the executor wallet
                could not be checked before payout (app/aml_flow.py)
"""
import os
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Deal, DealEvent, Incident, User
from app.money import deal_money, fmt_units
from app.terms import USDT_UNITS

PAYOUT_REVIEW_USDT = Decimal(os.getenv("PAYOUT_REVIEW_USDT", "1000"))
FAST_CYCLE_MINUTES = int(os.getenv("FAST_CYCLE_MINUTES", "10"))
PAIR_DEALS_7D = int(os.getenv("PAIR_DEALS_7D", "3"))
NEW_ACCOUNT_DAYS = int(os.getenv("NEW_ACCOUNT_DAYS", "7"))
NEW_ACCOUNT_FUNDED = int(os.getenv("NEW_ACCOUNT_FUNDED", "3"))
WALLET_CHANGE_HOURS = int(os.getenv("WALLET_CHANGE_HOURS", "24"))
LOST_DISPUTES = int(os.getenv("LOST_DISPUTES", "2"))

# Funded and not yet closed deals (money in the escrow)
FUNDED_OPEN = ("funded", "in_progress", "submitted", "refund_requested", "disputed", "releasing")


def fast_cycle(funded_at: datetime | None, submitted_at: datetime | None, approved_at: datetime | None,
               minutes: int = FAST_CYCLE_MINUTES) -> bool:
    """Pure function: submitted fast after the deposit AND accepted fast after submission (auto-approval does not count)."""
    if not (funded_at and submitted_at and approved_at):
        return False
    limit = timedelta(minutes=minutes)
    return timedelta(0) <= submitted_at - funded_at <= limit and timedelta(0) <= approved_at - submitted_at <= limit


async def _event_time(db: AsyncSession, deal_id: str, *, action: str | None = None, to_status: str | None = None,
                      last: bool = True) -> datetime | None:
    stmt = select(DealEvent.created_at).where(DealEvent.deal_id == deal_id)
    if action:
        stmt = stmt.where(DealEvent.action == action)
    if to_status:
        stmt = stmt.where(DealEvent.to_status == to_status)
    stmt = stmt.order_by(DealEvent.created_at.desc() if last else DealEvent.created_at).limit(1)
    return (await db.execute(stmt)).scalar_one_or_none()


async def payout_review_reasons(db: AsyncSession, deal: Deal, now: datetime | None = None) -> list[dict]:
    """Reasons to hold the executor payout until a human confirms. Empty - the payout goes out immediately."""
    now = now or datetime.utcnow()
    reasons: list[dict] = []
    _, _, payout = deal_money(deal)

    if payout >= int(PAYOUT_REVIEW_USDT * USDT_UNITS):
        reasons.append({"code": "amount", "payout": fmt_units(payout), "limit": format(PAYOUT_REVIEW_USDT.normalize(), "f")})

    funded_at = await _event_time(db, deal.id, to_status="funded", last=False)
    submitted_at = await _event_time(db, deal.id, action="submit")
    approved_at = await _event_time(db, deal.id, action="approve")
    if fast_cycle(funded_at, submitted_at, approved_at):
        reasons.append({"code": "fast_cycle", "minutes": FAST_CYCLE_MINUTES})

    if deal.customer_id and deal.executor_id:
        pair = (await db.execute(select(func.count()).select_from(Deal).where(
            Deal.customer_id == deal.customer_id, Deal.executor_id == deal.executor_id, Deal.id != deal.id,
            Deal.status.in_(("completed", "releasing")), Deal.status_changed_at >= now - timedelta(days=7),
        ))).scalar_one()
        if pair + 1 >= PAIR_DEALS_7D:
            reasons.append({"code": "same_pair", "count": pair + 1, "limit": PAIR_DEALS_7D})

    executor = await db.get(User, deal.executor_id) if deal.executor_id else None
    if executor is not None:
        if executor.created_at and executor.created_at > now - timedelta(days=NEW_ACCOUNT_DAYS):
            busy = (await db.execute(select(func.count()).select_from(Deal).where(
                Deal.executor_id == executor.telegram_id, Deal.status.in_(FUNDED_OPEN)))).scalar_one()
            if busy >= NEW_ACCOUNT_FUNDED:
                reasons.append({"code": "new_busy", "days": NEW_ACCOUNT_DAYS, "count": busy})

        accepted_at = await _event_time(db, deal.id, to_status="accepted")
        bound = executor.wallet_bound_at
        if accepted_at and bound and accepted_at - timedelta(hours=WALLET_CHANGE_HOURS) <= bound <= accepted_at:
            other_wallet = (await db.execute(select(Deal.id).where(
                Deal.executor_id == executor.telegram_id, Deal.id != deal.id, Deal.executor_wallet.is_not(None),
                Deal.executor_wallet != deal.executor_wallet).limit(1))).first()
            if other_wallet is not None:
                reasons.append({"code": "wallet_change", "hours": WALLET_CHANGE_HOURS})

        lost = (await db.execute(select(func.count()).select_from(DealEvent).join(Deal, Deal.id == DealEvent.deal_id)
                                 .where(Deal.executor_id == executor.telegram_id,
                                        DealEvent.action == "resolve_refund"))).scalar_one()
        if lost >= LOST_DISPUTES:
            reasons.append({"code": "lost_disputes", "count": lost})

    # LEG-03: the terms had suspicious words and staff never resolved the incident - the payout is not released
    from app.prohibited import PROHIBITED_KINDS
    words = (await db.execute(select(Incident.details).where(
        Incident.deal_id == deal.id, Incident.kind.in_(PROHIBITED_KINDS), Incident.status == "open"))).scalars().first()
    if words is not None:
        reasons.append({"code": "prohibited_words", "categories": (words or {}).get("categories", "")})

    # SEC-15: enforce mode only - red/yellow anywhere in the deal or the executor could not be checked
    from app import aml, aml_flow
    if reason := aml_flow.aml_reason(deal.aml, enforced=aml.enforced()):
        reasons.append(reason)
    return reasons

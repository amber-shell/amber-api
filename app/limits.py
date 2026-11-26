"""Pilot limits (SEC-03) and gas-drain protection (SEC-04).

Every escrow costs the platform gas (a deal cancelled after "Accept" leaves 0.15 TON in the escrow forever): without
limits an attacker with two accounts could mass-accept deals without paying and drain the operator wallet.

All numbers are environment variables (changed on prod without new code):
  MAX_DEAL_AMOUNT        maximum deal amount, USDT (default 100 - pilot limit)
  MIN_DEAL_AMOUNT        minimum amount, USDT (default 10, MON-01: with a 1 %
                         fee a smaller deal does not cover gas ~ 0.033 TON)
  MAX_ACTIVE_DEALS       open deals a person takes part in (default 10)
  MAX_UNPAID_ACCEPTED    accepted but unpaid deals per customer (default 3)
  CANCEL_STREAK_LIMIT    this many deals in a row a customer took to "Accepted" and did not pay (cancel/timeout) ->
  CANCEL_COOLDOWN_HOURS  ...new "Accepted" with them are unavailable for this many hours after the last (default 3 and 24)
  DEPLOYS_PER_DAY        escrows per day for the whole platform; exceeding - refusal and a critical incident (default 100)
"""
import os
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ChainOperation, Deal

MAX_DEAL_AMOUNT = Decimal(os.getenv("MAX_DEAL_AMOUNT", "100"))
MIN_DEAL_AMOUNT = Decimal(os.getenv("MIN_DEAL_AMOUNT", "10"))
MAX_ACTIVE_DEALS = int(os.getenv("MAX_ACTIVE_DEALS", "10"))
MAX_UNPAID_ACCEPTED = int(os.getenv("MAX_UNPAID_ACCEPTED", "3"))
CANCEL_STREAK_LIMIT = int(os.getenv("CANCEL_STREAK_LIMIT", "3"))
CANCEL_COOLDOWN = timedelta(hours=int(os.getenv("CANCEL_COOLDOWN_HOURS", "24")))
DEPLOYS_PER_DAY = int(os.getenv("DEPLOYS_PER_DAY", "100"))

CLOSED_STATUSES = ("completed", "refunded", "cancelled")


def amount_problem(amount: Decimal) -> str | None:
    if amount < MIN_DEAL_AMOUNT:
        return "amount_too_small"
    if amount > MAX_DEAL_AMOUNT:
        return "amount_too_large"
    return None


async def active_deals(db: AsyncSession, uid: str) -> int:
    return (await db.execute(select(func.count()).select_from(Deal).where(
        (Deal.customer_id == uid) | (Deal.executor_id == uid), Deal.status.notin_(CLOSED_STATUSES)))).scalar_one()


def streak_blocked(history: list[tuple[str, datetime]], now: datetime) -> bool:
    """history - the customer's deals taken to "Accepted", newest first: (status, when it changed).
    The last CANCEL_STREAK_LIMIT in a row were cancelled without payment, and the last one recently. Pure function (tests)."""
    recent = history[:CANCEL_STREAK_LIMIT]
    if len(recent) < CANCEL_STREAK_LIMIT or any(status != "cancelled" for status, _ in recent):
        return False
    return now - recent[0][1] < CANCEL_COOLDOWN


async def customer_accept_problem(db: AsyncSession, customer_id: str, now: datetime) -> str | None:
    """Whether this customer's deal may move to "Accepted" now (= escrow deploy at the platform's expense)."""
    unpaid = (await db.execute(select(func.count()).select_from(Deal).where(
        Deal.customer_id == customer_id, Deal.status == "accepted"))).scalar_one()
    if unpaid >= MAX_UNPAID_ACCEPTED:
        return "customer_unpaid_limit"
    # Taken to "Accepted" - they have a deposit deadline (set on "Accept"); open accepted deals are not counted
    rows = (await db.execute(select(Deal.status, Deal.status_changed_at).where(
        Deal.customer_id == customer_id, Deal.deposit_deadline.is_not(None), Deal.status != "accepted")
        .order_by(Deal.deposit_deadline.desc()).limit(CANCEL_STREAK_LIMIT))).all()
    if streak_blocked([(s, t) for s, t in rows], now):
        return "customer_cooldown"
    return None


async def deploys_today(db: AsyncSession, now: datetime) -> int:
    return (await db.execute(select(func.count()).select_from(ChainOperation).where(
        ChainOperation.kind == "deploy", ChainOperation.created_at > now - timedelta(days=1)))).scalar_one()


def public_limits() -> dict:
    """For the create form (/api/me): show the amount limits in advance."""
    return {"min_amount": format(MIN_DEAL_AMOUNT.normalize(), "f"), "max_amount": format(MAX_DEAL_AMOUNT.normalize(), "f"),
            "max_active_deals": MAX_ACTIVE_DEALS}

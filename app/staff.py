"""Staff roles: owner, arbiters, dispatchers, deputy, analysts.

- Owner - exactly one, their Telegram ID is in .env (`OWNER_TELEGRAM_ID`). Has ALL roles and alone assigns and removes
  the others (in the Mini App, Staff screen).
- Everyone else - in the `staff` table: one row = "person + role", one person may have several roles
  (e.g. both arbiter and dispatcher). Rows are never deleted, removal - the removed_at mark.
- Roles:
    arbiter    - decides disputes (Arbitration section);
    dispatcher - handles technical problems with money and escrows (Control section). Buttons that move money
                 in Control - owner only.
    deputy     - the owner's deputy (OPS-05): may TURN ON the "Payout pause"
                 if the owner is unavailable (lifting the pause - owner only; the owner gets a message immediately).
                 To see Control, the dispatcher role is also needed.
    analyst    - business analyst: sees the Analytics section - aggregate numbers only (users, deals,
                 volumes, revenue, costs), without names, Telegram IDs or wallets. Does not touch money or deals.
- An arbiter cannot decide a dispute in a deal they are a party to: role resolution in main.py guarantees this
  (a deal party always gets the customer/executor role, never arbiter).
"""
import os

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Staff

OWNER_ID = (os.getenv("OWNER_TELEGRAM_ID") or "").strip() or None
ROLE_ARBITER = "arbiter"
ROLE_DISPATCHER = "dispatcher"
ROLE_DEPUTY = "deputy"
ROLE_ANALYST = "analyst"
ROLES = (ROLE_ARBITER, ROLE_DISPATCHER, ROLE_DEPUTY, ROLE_ANALYST)

if OWNER_ID is None:
    print("[STAFF] OWNER_TELEGRAM_ID is not set: there is no owner, nobody can assign staff")


def is_owner(uid: str | None) -> bool:
    return OWNER_ID is not None and uid == OWNER_ID


async def roles_of(db: AsyncSession, uid: str) -> list[str]:
    """A person's active roles (the owner has all)."""
    if is_owner(uid):
        return list(ROLES)
    rows = (await db.execute(
        select(Staff.role).where(Staff.telegram_id == uid, Staff.removed_at.is_(None))
    )).scalars().all()
    return [r for r in ROLES if r in rows]


async def has_role(db: AsyncSession, uid: str, role: str) -> bool:
    if is_owner(uid):
        return True
    row = (await db.execute(
        select(Staff.id).where(Staff.telegram_id == uid, Staff.role == role, Staff.removed_at.is_(None))
    )).first()
    return row is not None


async def is_arbiter(db: AsyncSession, uid: str) -> bool:
    return await has_role(db, uid, ROLE_ARBITER)


async def is_dispatcher(db: AsyncSession, uid: str) -> bool:
    return await has_role(db, uid, ROLE_DISPATCHER)


async def is_deputy(db: AsyncSession, uid: str) -> bool:
    return await has_role(db, uid, ROLE_DEPUTY)


async def is_analyst(db: AsyncSession, uid: str) -> bool:
    return await has_role(db, uid, ROLE_ANALYST)


async def staff_ids(db: AsyncSession, role: str) -> list[str]:
    """All active staff with a role: the owner + assigned ones."""
    ids = (await db.execute(
        select(Staff.telegram_id).where(Staff.role == role, Staff.removed_at.is_(None))
    )).scalars().all()
    result = [OWNER_ID] if OWNER_ID else []
    result += [i for i in ids if i != OWNER_ID]
    return result


async def arbiter_ids(db: AsyncSession) -> list[str]:
    return await staff_ids(db, ROLE_ARBITER)

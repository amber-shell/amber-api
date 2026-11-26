"""GROW-03: source labels - where the user came from.

A Mini App link carries one launch parameter (`startapp=...`). Telegram puts it into the signed launch data
(initData, field `start_param`), so the server reads it itself - the frontend passes nothing and cannot forge it.
The user stores the FIRST source: written once, when the person first opened AmberShell, and never
changed. Users who came before sources were tracked have no source (NULL).

Source kinds (users.source):
  ref     - label link `ref_<label>` (channel, post, partner): the label is invented by whoever makes the link;
  deal    - deal link `deal_<uuid>`: the person was brought by the deal creator (users.referred_by);
  invite  - personal link `invite_<code>`: brought by the link owner;
  passport - "Deal passport" link `passport_<code>` (GROW-05): brought by the passport owner;
  direct  - opened without a parameter (bot menu, search, a link without startapp);
  other   - any other parameter (`control`, an outdated format) - the parameter itself goes to source_label.

A label is lowercase Latin letters, digits, `_` and `-`, up to 32 characters (Telegram allows
A-Z, a-z, 0-9, `_`, `-`, up to 64 characters in the parameter). Case is lowered: `ref_VC` and `ref_vc` are one label.
Link: <Mini App link>?startapp=ref_<label>, e.g. https://t.me/ambershell_bot/AmberShellApp?startapp=ref_vc_post.
"""
import re
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Deal, User
from app.security import verify_telegram_init_data
from app.staff import is_owner

KIND_REF, KIND_DEAL, KIND_INVITE, KIND_DIRECT, KIND_OTHER = "ref", "deal", "invite", "direct", "other"
KIND_PASSPORT = "passport"
KINDS = (KIND_REF, KIND_DEAL, KIND_INVITE, KIND_PASSPORT, KIND_DIRECT, KIND_OTHER)

START_PARAM_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LABEL_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
INVITE_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")

# A deal is "paid" if it ever reached the deposit (a refund after the deposit is also a paid deal)
PAID_STATUSES = ("funded", "in_progress", "submitted", "refund_requested", "disputed", "releasing",
                 "completed", "refunding", "refunded")


def parse_start_param(param) -> dict:
    """Pure function: launch parameter -> {kind, label, deal_id, invite_code}. Junk is not stored."""
    out = {"kind": KIND_DIRECT, "label": None, "deal_id": None, "invite_code": None, "passport_code": None}
    if not param:
        return out
    if not isinstance(param, str) or not START_PARAM_RE.match(param):
        out["kind"] = KIND_OTHER   # cannot happen in signed data; the parameter itself is not stored
        return out
    if param.startswith("ref_"):
        label = param[len("ref_"):].lower()
        if LABEL_RE.match(label):
            out.update(kind=KIND_REF, label=label)
            return out
    elif param.startswith("deal_"):
        try:
            out.update(kind=KIND_DEAL, deal_id=str(uuid.UUID(param[len("deal_"):])))
            return out
        except ValueError:
            pass
    elif param.startswith("invite_"):
        code = param[len("invite_"):]
        if INVITE_RE.match(code):
            out.update(kind=KIND_INVITE, invite_code=code)
            return out
    elif param.startswith("passport_"):
        code = param[len("passport_"):]
        if INVITE_RE.match(code):
            out.update(kind=KIND_PASSPORT, passport_code=code)
            return out
    out.update(kind=KIND_OTHER, label=param)
    return out


def deal_creator_id(deal: Deal) -> str | None:
    return deal.executor_id if deal.created_by == "executor" else deal.customer_id


async def apply_first_source(db: AsyncSession, user: User, param, now: datetime | None = None) -> None:
    """Write the first source for a NEW user (called only on creation, before db.add).
    The deal or invite link is not found (deleted, the link was changed) - the kind stays, "brought by" is empty."""
    info = parse_start_param(param)
    user.source = info["kind"]
    user.source_label = info["label"]
    user.source_at = now or datetime.utcnow()
    if info["kind"] == KIND_DEAL:
        deal = await db.get(Deal, info["deal_id"])
        if deal is not None:
            user.source_deal_id = deal.id
            user.referred_by = deal_creator_id(deal)
    elif info["kind"] == KIND_INVITE:
        user.source_label = info["invite_code"]
        owner = (await db.execute(select(User.telegram_id).where(User.invite_code == info["invite_code"]))).first()
        if owner is not None:
            user.referred_by = owner[0]
    elif info["kind"] == KIND_PASSPORT:
        user.source_label = info["passport_code"]
        owner = (await db.execute(select(User.telegram_id).where(User.passport_code == info["passport_code"]))).first()
        if owner is not None:
            user.referred_by = owner[0]
    if user.referred_by == user.telegram_id:   # just in case: a user cannot refer themselves
        user.referred_by = None
    print(f"[SOURCE] new user {user.telegram_id}: {user.source}"
          f"{' ' + user.source_label if user.source_label else ''}"
          f"{' from ' + user.referred_by if user.referred_by else ''}")


# --- Summary for the owner (the business analytics screen is built on it) ---

router = APIRouter(prefix="/api/admin")


@router.get("/sources")
async def sources_summary(
    days: int = Query(0, ge=0, le=3650),
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """How many people came from each source and how many of them reached a paid deal.
    days = 0 - all time, otherwise - those who came in the last N days. Owner only."""
    if not is_owner(str(current_user.get("id"))):
        raise HTTPException(403, "owner_only")

    since = datetime.utcnow() - timedelta(days=days) if days else None
    cond = [User.created_at >= since] if since else []

    paid_customer = select(Deal.id).where(Deal.customer_id == User.telegram_id, Deal.status.in_(PAID_STATUSES))
    paid_executor = select(Deal.id).where(Deal.executor_id == User.telegram_id, Deal.status.in_(PAID_STATUSES))
    paid = (paid_customer.exists() | paid_executor.exists())
    paid_count = func.count().filter(paid)

    async def grouped(*cols, extra=()):
        q = select(*cols, func.count(), paid_count).where(*cond, *extra).group_by(*cols)
        return (await db.execute(q)).all()

    by_kind = [{"source": k or "unknown", "users": n, "paid": p}
               for k, n, p in await grouped(User.source)]
    labels = [{"label": label, "users": n, "paid": p}
              for label, n, p in await grouped(User.source_label, extra=(User.source == KIND_REF,))]
    ref_rows = await grouped(User.referred_by, extra=(User.referred_by.is_not(None),))
    names = {}
    if ref_rows:
        ids = [r[0] for r in ref_rows]
        names = {u.telegram_id: u for u in (await db.execute(select(User).where(User.telegram_id.in_(ids)))).scalars()}
    referrers = []
    for rid, n, p in ref_rows:
        u = names.get(rid)
        referrers.append({"telegram_id": rid, "first_name": u.first_name if u else None,
                          "username": u.username if u else None, "users": n, "paid": p})

    by_kind.sort(key=lambda r: -r["users"])
    labels.sort(key=lambda r: -r["users"])
    referrers.sort(key=lambda r: -r["users"])
    return {"days": days, "by_source": by_kind, "labels": labels[:100], "referrers": referrers[:100]}

"""Control -> "Addresses and lists" (SEC-15): address blocklist and allowlist and the address card
(check history, deals where the wallet is a party or a deposit sender).

Permissions (rule "stricter - any dispatcher, softer - owner only"):
  - add to the BLOCKLIST, remove from the ALLOWLIST - any dispatcher (this only tightens checks);
  - add to the ALLOWLIST, remove from the BLOCKLIST - owner only: in enforce mode the allowlist lifts the red
    level and lets the payout through - a staff member must not be able to "launder" an accomplice's wallet.
A note is always required. List rows are never deleted (app/aml.py: removal closes the entry) - it is a log.
"Check now" - a fresh request to all sources (aml_checks log, context manual), any dispatcher.
"""
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import aml
from app.aml_flow import display, worst
from app.chain.client import get_network
from app.control import _iso, _names, require_dispatcher
from app.database import get_db
from app.models import AmlCheck, AmlListEntry, Deal
from app.security import verify_telegram_init_data
from app.staff import is_owner
from app.terms import format_deal_number

router = APIRouter(prefix="/api/control/aml")

CONTEXT_MANUAL = "manual"
HISTORY_LIMIT = 100       # removed list entries in the "History" tab
CHECKS_LIMIT = 20         # recent checks in the address card
DEALS_LIMIT = 20


class ListAdd(BaseModel):
    address: str = Field(min_length=1, max_length=100)
    kind: Literal["block", "allow"]
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]   # whitespace is not a note


class ListRemove(BaseModel):
    address: str = Field(min_length=1, max_length=100)
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]   # whitespace is not a note


class AddressBody(BaseModel):
    address: str = Field(min_length=1, max_length=100)


def can_change(uid: str, kind: str, removing: bool) -> bool:
    """Pure permission function: any dispatcher may tighten, only the owner may soften."""
    softens = (kind == aml.LIST_ALLOW) != removing   # add to the allowlist or remove from the blocklist
    return is_owner(uid) or not softens


def _raw(address: str) -> str:
    try:
        return aml.normalize(address)
    except aml.AmlError as e:
        raise HTTPException(400, e.code)


def entry_dto(e: AmlListEntry, names: dict[str, str]) -> dict:
    return {
        "id": e.id, "address": e.address, "display": display(e.address, get_network()), "kind": e.kind,
        "note": e.note, "added_by": names.get(e.added_by, e.added_by), "added_at": _iso(e.added_at),
        "removed_by": names.get(e.removed_by, e.removed_by) if e.removed_by else None,
        "removed_at": _iso(e.removed_at), "removed_note": e.removed_note,
    }


def check_dto(c: AmlCheck, deals: dict[str, Deal]) -> dict:
    d = deals.get(c.deal_id) if c.deal_id else None
    return {
        "id": c.id, "level": c.level, "context": c.context, "findings": c.findings or [],
        "checked_at": _iso(c.checked_at), "expires_at": _iso(c.expires_at),
        "failed": (c.sources or {}).get("failed") or [],
        "deal": {"id": d.id, "number": format_deal_number(d.number, d.created_at), "title": d.title} if d else None,
    }


def rights(uid: str, entry: AmlListEntry | None) -> dict:
    """Which buttons to show in the address card."""
    kind = entry.kind if entry else None
    return {
        "block": kind != aml.LIST_BLOCK and can_change(uid, aml.LIST_BLOCK, False),
        "allow": kind != aml.LIST_ALLOW and can_change(uid, aml.LIST_ALLOW, False),
        "remove": kind is not None and can_change(uid, kind, True),
        "is_owner": is_owner(uid),
    }


@router.get("/lists")
async def get_lists(view: Literal["active", "history"] = Query("active"),
                    current_user: dict = Depends(verify_telegram_init_data), db: AsyncSession = Depends(get_db)):
    await require_dispatcher(db, current_user)
    stmt = select(AmlListEntry)
    if view == "active":
        stmt = stmt.where(AmlListEntry.removed_at.is_(None)).order_by(AmlListEntry.added_at.desc())
    else:
        stmt = stmt.where(AmlListEntry.removed_at.is_not(None)).order_by(AmlListEntry.removed_at.desc()).limit(HISTORY_LIMIT)
    rows = (await db.execute(stmt)).scalars().all()
    names = await _names(db, [r.added_by for r in rows] + [r.removed_by for r in rows])
    return {"entries": [entry_dto(r, names) for r in rows]}


@router.get("/address")
async def get_address(q: str = Query(min_length=1, max_length=100),
                      current_user: dict = Depends(verify_telegram_init_data), db: AsyncSession = Depends(get_db)):
    """Address card: list status, list history, recent checks, deals with this wallet."""
    uid = await require_dispatcher(db, current_user)
    raw = _raw(q)
    shown = display(raw, get_network())
    history = (await db.execute(select(AmlListEntry).where(AmlListEntry.address == raw)
                                .order_by(AmlListEntry.added_at.desc()))).scalars().all()
    entry = next((e for e in history if e.removed_at is None), None)
    checks = (await db.execute(select(AmlCheck).where(AmlCheck.address == raw)
                               .order_by(AmlCheck.checked_at.desc()).limit(CHECKS_LIMIT))).scalars().all()
    # Deals: a party's wallet (stored in the deal in the "usual" form, as in Profile) or found in the deal's AML results
    # (e.g. a deposit sender paying from another wallet - stored there as a raw address)
    deals = (await db.execute(select(Deal).where(or_(
        Deal.customer_wallet == shown, Deal.executor_wallet == shown, cast(Deal.aml, String).contains(raw),
    )).order_by(Deal.created_at.desc()).limit(DEALS_LIMIT))).scalars().all()
    by_id = {d.id: d for d in deals}
    missing = {c.deal_id for c in checks if c.deal_id and c.deal_id not in by_id}
    if missing:
        by_id.update({d.id: d for d in (await db.execute(select(Deal).where(Deal.id.in_(missing)))).scalars().all()})
    names = await _names(db, [h.added_by for h in history] + [h.removed_by for h in history])
    roles = []
    for d in deals:
        role = ("customer" if d.customer_wallet == shown else "executor" if d.executor_wallet == shown else "sender")
        roles.append({"id": d.id, "number": format_deal_number(d.number, d.created_at), "title": d.title,
                      "status": d.status, "role": role,
                      "aml_level": worst(v["level"] for v in (d.aml or {}).values() if isinstance(v, dict)
                                         and v.get("level")) if d.aml else None})
    return {
        "address": raw, "display": shown,
        "entry": entry_dto(entry, names) if entry else None,
        "history": [entry_dto(h, names) for h in history],
        "checks": [check_dto(c, by_id) for c in checks],
        "deals": roles,
        "can": rights(uid, entry),
    }


@router.post("/lists")
async def add_to_list(payload: ListAdd, current_user: dict = Depends(verify_telegram_init_data),
                      db: AsyncSession = Depends(get_db)):
    uid = await require_dispatcher(db, current_user)
    if not can_change(uid, payload.kind, removing=False):
        raise HTTPException(403, "owner_only")
    raw = _raw(payload.address)
    current = await aml.list_entry(db, raw)
    if current is not None and current.kind == payload.kind:
        raise HTTPException(409, "aml_list_exists")
    if current is not None and not can_change(uid, current.kind, removing=True):
        raise HTTPException(403, "owner_only")      # moving from blocklist to allowlist = removing from the blocklist
    try:
        await aml.list_add(db, raw, payload.kind, payload.note, uid)
    except aml.AmlError as e:
        raise HTTPException(409 if e.code == "aml_list_exists" else 400, e.code)
    await db.commit()
    print(f"[AML] {uid}: {raw} -> list {payload.kind} - {payload.note[:200]!r}")
    return {"success": True}


@router.post("/lists/remove")
async def remove_from_list(payload: ListRemove, current_user: dict = Depends(verify_telegram_init_data),
                           db: AsyncSession = Depends(get_db)):
    uid = await require_dispatcher(db, current_user)
    raw = _raw(payload.address)
    current = await aml.list_entry(db, raw)
    if current is None:
        raise HTTPException(404, "aml_list_missing")
    if not can_change(uid, current.kind, removing=True):
        raise HTTPException(403, "owner_only")
    await aml.list_remove(db, raw, payload.note, uid)
    await db.commit()
    print(f"[AML] {uid}: {raw} removed from list {current.kind} - {payload.note[:200]!r}")
    return {"success": True}


@router.post("/check")
async def check_now(payload: AddressBody, current_user: dict = Depends(verify_telegram_init_data),
                    db: AsyncSession = Depends(get_db)):
    """Fresh check of an address against all sources (not from cache)."""
    uid = await require_dispatcher(db, current_user)
    raw = _raw(payload.address)
    if not aml.enabled():
        raise HTTPException(409, "aml_off")
    result = await aml.check_address(db, raw, context=CONTEXT_MANUAL, fresh=True, now=datetime.utcnow())
    print(f"[AML] {uid}: manual check {raw} - {result.level} {result.codes}")
    await db.commit()
    return result.to_dict()

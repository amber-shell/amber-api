"""Control section: incidents - technical problems with money and escrows, for dispatchers.

- Visible to: the owner and staff with the dispatcher role (app/staff.py).
- "Take" - any dispatcher (only the owner may take over someone else's incident). Acting (resolving
  with a note, owner buttons) is allowed only on an incident taken by yourself:
  so two people never work on the same problem at once.
- While a worker operation is running for the incident's deal, no actions are allowed - neither money buttons nor
  "resolve": a second operation on top of the first would produce a failed task and a false incident.
- Buttons that move money (retry payout / fee, return to the customer, retry a failed operation) -
  owner ONLY; two-person confirmation - before mainnet.
  A button does not send money itself: it enqueues a worker operation (the same queue and checks as the system),
  and the contract physically cannot send money to anyone but the customer, the executor and the fee wallet.
  The incident closes itself when the worker completes the operation.
- SEC-02 "Payout pause" (app/safety.py): visible to all dispatchers (state, reason, how many operations wait, circuit
  breaker limit usage); turned on by the owner or the deputy, turned off by the owner only, with a required note;
  every toggle is recorded in the Control log ("Resolved" tab). Lifting the pause closes the `safety_limit` incident.
"""
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chain.config import CHAIN_ENABLED
from app.chain.deal_escrow import (
    BALANCE_OPS, NO_RETRY_OPS, OP_ACTIVE, OP_RELEASE, OP_RETRY_FEE, OP_RETRY_PAYOUT, OP_RETURN, enqueue,
)
from app.database import get_db
from app.incidents import (
    SEV_CRITICAL, SEV_WARNING, STATUS_OPEN, STATUS_RESOLVED, notify_staff, record_staff_action, resolve_open,
)
from app.bot_texts import Msg
from app import safety
from app.models import ChainOperation, Deal, Incident, User
from app.security import verify_telegram_init_data
from app.staff import OWNER_ID, is_deputy, is_dispatcher, is_owner
from app.terms import format_deal_number
from app.prohibited import PROHIBITED_KINDS

router = APIRouter(prefix="/api/control")

# Which owner buttons are available for the incident kind
OWNER_ACTIONS = {
    "funds_after_release": ["retry_payout", "retry_fee", "return_to_customer"],
    "operation_failed": ["retry_operation"],
}
ACTION_OPS = {"retry_payout": OP_RETRY_PAYOUT, "retry_fee": OP_RETRY_FEE, "return_to_customer": OP_RETURN}


class IncidentNote(BaseModel):
    # A note is required: surrounding whitespace is stripped BEFORE the length check (otherwise " " passed as a note)
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class PauseBody(BaseModel):
    paused: bool
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class IncidentAction(BaseModel):
    action: Literal["retry_payout", "retry_fee", "return_to_customer", "retry_operation"]
    note: str = Field(min_length=1, max_length=2000)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


async def require_dispatcher(db: AsyncSession, current_user: dict) -> str:
    uid = str(current_user["id"])
    if not await is_dispatcher(db, uid):
        raise HTTPException(403, "dispatchers_only")
    return uid


async def _names(db: AsyncSession, ids) -> dict[str, str]:
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    users = (await db.execute(select(User).where(User.telegram_id.in_(ids)))).scalars().all()
    return {u.telegram_id: (f"@{u.username}" if u.username else (u.first_name or u.telegram_id)) for u in users}


async def active_tasks(db: AsyncSession, deal_ids) -> dict[str, ChainOperation]:
    """Unfinished worker operation per deal (the oldest one) - while it exists, incident actions are closed."""
    deal_ids = [d for d in set(deal_ids) if d]
    if not deal_ids:
        return {}
    rows = (await db.execute(select(ChainOperation).where(
        ChainOperation.deal_id.in_(deal_ids), ChainOperation.status.in_(OP_ACTIVE)).order_by(ChainOperation.id)
    )).scalars().all()
    result: dict[str, ChainOperation] = {}
    for op in rows:
        result.setdefault(op.deal_id, op)
    return result


def incident_dto(i: Incident, deal: Deal | None, names: dict[str, str], uid: str,
                 task: ChainOperation | None = None) -> dict:
    owner = is_owner(uid)
    # Payout under review (payout_review): the release operation is queued with review=required - this is not "a task is
    # running" but "waiting for your decision": show the confirm button (dispatcher or owner, not a party)
    held = task is not None and (task.params or {}).get("review") == "required"
    if held:
        task = None
    return {
        "id": i.id,
        "kind": i.kind,
        "severity": i.severity,
        "status": i.status,
        "auto": i.auto,
        "details": i.details or {},
        "first_seen_at": _iso(i.first_seen_at),
        "last_seen_at": _iso(i.last_seen_at),
        "seen_count": i.seen_count,
        "assignee": {"is_me": i.assignee_id == uid, "name": names.get(i.assignee_id, i.assignee_id)}
        if i.assignee_id else None,
        "resolved_at": _iso(i.resolved_at),
        "resolved_by": (names.get(i.resolved_by, i.resolved_by) if i.resolved_by else ("system" if i.resolved_at else None)),
        "resolution_note": i.resolution_note,
        "deal": {
            "id": deal.id, "number": format_deal_number(deal.number, deal.created_at), "title": deal.title,
            "status": deal.status, "escrow_address": deal.escrow_address,
        } if deal else None,
        # Owner buttons allowed for the incident kind; the frontend shows them only to whoever took the incident
        # and only while there is no active operation (the server checks the same)
        "owner_actions": [] if (i.details or {}).get("op_kind") in NO_RETRY_OPS else
        OWNER_ACTIONS.get(i.kind, []) if owner and i.status == STATUS_OPEN and CHAIN_ENABLED else [],
        "active_task": {"op_id": task.id, "kind": task.kind} if task and i.status == STATUS_OPEN else None,
        "review_actions": ["approve_payout", "reject_payout"] if i.kind == "payout_review" and held
        and i.status == STATUS_OPEN and deal is not None and uid not in (deal.customer_id, deal.executor_id)
        # LEG-03: prohibited terms - the deal can be cancelled only before the deposit (after it - via payout review)
        else ["cancel_deal"] if i.kind in PROHIBITED_KINDS and i.status == STATUS_OPEN and deal is not None
        and deal.status in ("created", "requested", "accepted") and uid not in (deal.customer_id, deal.executor_id)
        else [],
    }


SEVERITY_ORDER = case((Incident.severity == SEV_CRITICAL, 0), (Incident.severity == SEV_WARNING, 1), else_=2)


@router.get("/summary")
async def control_summary(current_user: dict = Depends(verify_telegram_init_data), db: AsyncSession = Depends(get_db)):
    """Counters for the badge in the bottom menu."""
    await require_dispatcher(db, current_user)
    row = (await db.execute(select(
        func.count(),
        func.count().filter(Incident.severity == SEV_CRITICAL),
        func.count().filter(Incident.assignee_id.is_(None)),
    ).where(Incident.status == STATUS_OPEN))).one()
    return {"open": row[0], "critical": row[1], "unassigned": row[2]}


@router.get("/incidents")
async def list_incidents(
    view: Literal["open", "resolved"] = "open",
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Open (critical first, oldest first within) or the 100 latest resolved (including those handled by the system)."""
    uid = await require_dispatcher(db, current_user)
    if view == "open":
        stmt = (select(Incident).where(Incident.status == STATUS_OPEN)
                .order_by(SEVERITY_ORDER, Incident.first_seen_at))
    else:
        stmt = (select(Incident).where(Incident.status == STATUS_RESOLVED)
                .order_by(Incident.resolved_at.desc()).limit(100))
    rows = (await db.execute(stmt)).scalars().all()
    deal_ids = {i.deal_id for i in rows if i.deal_id}
    deals = {d.id: d for d in (await db.execute(select(Deal).where(Deal.id.in_(deal_ids)))).scalars().all()} if deal_ids else {}
    names = await _names(db, [x for i in rows for x in (i.assignee_id, i.resolved_by)])
    tasks = await active_tasks(db, deal_ids) if view == "open" else {}
    return {"incidents": [incident_dto(i, deals.get(i.deal_id), names, uid, tasks.get(i.deal_id)) for i in rows]}


async def _load_open(db: AsyncSession, incident_id: int) -> Incident:
    incident = await db.get(Incident, incident_id, with_for_update=True)
    if incident is None:
        raise HTTPException(404, "incident_not_found")
    if incident.status != STATUS_OPEN:
        raise HTTPException(409, "incident_closed")
    return incident


async def _require_mine_and_idle(db: AsyncSession, incident: Incident, uid: str) -> None:
    """Acting is allowed only on your own incident and only while the worker is doing nothing for that deal."""
    if incident.assignee_id != uid:
        raise HTTPException(409, "take_first")
    if incident.deal_id and (await active_tasks(db, [incident.deal_id])):
        raise HTTPException(409, "operation_pending")


@router.post("/incidents/{incident_id}/take")
async def take_incident(incident_id: int, current_user: dict = Depends(verify_telegram_init_data),
                        db: AsyncSession = Depends(get_db)):
    """Take the incident. Only the owner may take over someone else's."""
    uid = await require_dispatcher(db, current_user)
    incident = await _load_open(db, incident_id)
    if incident.assignee_id and incident.assignee_id != uid and not is_owner(uid):
        raise HTTPException(409, "incident_taken")
    incident.assignee_id, incident.taken_at = uid, datetime.utcnow()
    await db.commit()
    return {"success": True}


@router.post("/incidents/{incident_id}/resolve")
async def resolve_incident_endpoint(incident_id: int, payload: IncidentNote,
                                    current_user: dict = Depends(verify_telegram_init_data),
                                    db: AsyncSession = Depends(get_db)):
    """Resolve with a note "what was found / what was done"."""
    uid = await require_dispatcher(db, current_user)
    incident = await _load_open(db, incident_id)
    await _require_mine_and_idle(db, incident, uid)
    incident.status, incident.resolved_at, incident.resolved_by = STATUS_RESOLVED, datetime.utcnow(), uid
    incident.resolution_note = payload.note.strip()
    await db.commit()
    print(f"[CONTROL] {uid} resolved incident {incident_id} ({incident.kind}): {incident.resolution_note}")
    return {"success": True}


@router.post("/incidents/{incident_id}/action")
async def incident_action(incident_id: int, payload: IncidentAction,
                          current_user: dict = Depends(verify_telegram_init_data),
                          db: AsyncSession = Depends(get_db)):
    """Owner button: enqueue a worker operation. The incident closes itself when the operation completes."""
    uid = str(current_user["id"])
    if not is_owner(uid):
        raise HTTPException(403, "owner_only")
    if not CHAIN_ENABLED:
        raise HTTPException(409, "chain_disabled")
    incident = await _load_open(db, incident_id)
    if payload.action not in OWNER_ACTIONS.get(incident.kind, []):
        raise HTTPException(400, "action_not_allowed")
    await _require_mine_and_idle(db, incident, uid)
    deal = await db.get(Deal, incident.deal_id, with_for_update=True) if incident.deal_id else None
    if deal is None or not deal.escrow_address:
        raise HTTPException(409, "no_escrow")
    details = dict(incident.details or {})

    if payload.action == "retry_operation":
        failed = await db.get(ChainOperation, int(details.get("op_id", 0)))
        if failed is None:
            raise HTTPException(409, "operation_not_found")
        kind = failed.kind
        if kind in NO_RETRY_OPS:
            # Deposit delivery, TON for gas and tUSDT faucet: a retry would send a stale signature or the money a second time
            raise HTTPException(409, "operation_not_retryable")
        # The worker recomputes the amount and "how much will remain" from the current balance
        params = {k: v for k, v in (failed.params or {}).items() if k not in ("expect_left", "incident_id")}
        if kind in BALANCE_OPS and kind != OP_RETURN:
            params.pop("amount", None)
    else:
        kind = ACTION_OPS[payload.action]
        params = {}
        if payload.action == "return_to_customer":
            amount = int(details.get("balance") or 0)
            if amount <= 0:
                raise HTTPException(409, "nothing_to_return")
            params["amount"] = amount
    params["incident_id"] = incident.id
    op = enqueue(db, deal.id, kind, params)
    await db.flush()
    details["actions"] = [*details.get("actions", []), {
        "action": payload.action, "op_id": op.id, "by": uid, "at": _iso(datetime.utcnow()), "note": payload.note.strip(),
    }]
    incident.details = details
    await db.commit()
    print(f"[CONTROL] owner {uid}: incident {incident_id} -> operation {kind} No. {op.id} ({payload.note.strip()})")
    return {"success": True, "op_id": op.id}


@router.post("/incidents/{incident_id}/approve_payout")
async def approve_payout(incident_id: int, payload: IncidentNote,
                         current_user: dict = Depends(verify_telegram_init_data),
                         db: AsyncSession = Depends(get_db)):
    """"Trust and payout review": a dispatcher or the owner confirms a payout held by the worker (trust.py).
    Not allowed on an incident not taken by you, nor on a deal where the confirming person is a party. The worker sends
    the payout the usual way (with the circuit breaker and pause); the incident closes itself when the operation completes."""
    uid = await require_dispatcher(db, current_user)
    incident = await _load_open(db, incident_id)
    if incident.kind != "payout_review":
        raise HTTPException(400, "action_not_allowed")
    if incident.assignee_id != uid:
        raise HTTPException(409, "take_first")
    deal = await db.get(Deal, incident.deal_id, with_for_update=True) if incident.deal_id else None
    if deal is None:
        raise HTTPException(409, "no_escrow")
    if uid in (deal.customer_id, deal.executor_id):
        raise HTTPException(409, "party_conflict")
    details = dict(incident.details or {})
    op = await db.get(ChainOperation, int(details.get("op_id") or 0), with_for_update=True)
    if op is None or op.kind != OP_RELEASE or op.status not in OP_ACTIVE or (op.params or {}).get("review") != "required":
        raise HTTPException(409, "nothing_to_approve")
    now = _iso(datetime.utcnow())
    op.params = {**(op.params or {}), "review": "approved", "review_approved_by": uid, "review_approved_at": now}
    details["actions"] = [*details.get("actions", []), {
        "action": "approve_payout", "op_id": op.id, "by": uid, "at": now, "note": payload.note.strip()}]
    incident.details = details
    await db.commit()
    print(f"[CONTROL] {uid}: payout for deal {deal.number} confirmed (operation No. {op.id}): {payload.note.strip()}")
    return {"success": True, "op_id": op.id}


# ---------------------------------------------------------------------------------------------------------------
# SEC-02: "Payout pause"

async def safety_dto(db: AsyncSession, uid: str) -> dict:
    pause = await safety.get_pause(db)
    names = await _names(db, [pause.get("by")])
    breach = pause.get("breach")
    return {
        "paused": bool(pause.get("on")),
        "reason": pause.get("reason") if pause.get("on") else None,
        "by": names.get(pause.get("by"), pause.get("by")) if pause.get("by") else None,
        "at": pause["at"] + "Z" if pause.get("at") else None,
        "note": pause.get("note"),
        "breach": breach if pause.get("on") else None,
        "waiting": await safety.waiting_count(db),
        "usage": await safety.usage_view(db),
        # Turning the pause on - owner or deputy (OPS-05); turning it off - owner only
        "can_pause": is_owner(uid) or await is_deputy(db, uid),
        "can_resume": is_owner(uid),
    }


@router.get("/safety")
async def get_safety(current_user: dict = Depends(verify_telegram_init_data), db: AsyncSession = Depends(get_db)):
    """Pause state and circuit breaker limit usage (for the card at the top of Control)."""
    uid = await require_dispatcher(db, current_user)
    return await safety_dto(db, uid)


@router.get("/operator")
async def get_operator_funds(current_user: dict = Depends(verify_telegram_init_data), db: AsyncSession = Depends(get_db)):
    """Operator wallet: TON balance, spending per day and the "days left" forecast (written by the watcher,
    app/operator_funds.py). In simulate mode there is no wallet - {"enabled": false}."""
    await require_dispatcher(db, current_user)
    from app import operator_funds
    from app.incidents import get_state
    state = await get_state(db, operator_funds.STATE_KEY)
    if not CHAIN_ENABLED or not state:
        return {"enabled": False}
    fc = operator_funds.forecast(state, datetime.utcnow())
    nano = 1_000_000_000
    return {
        "enabled": True,
        "address": state.get("address"),
        "at": _iso(datetime.fromisoformat(state["at"])) if state.get("at") else None,
        "balance": f"{fc['balance'] / nano:.2f}" if fc["balance"] is not None else None,
        "per_day": f"{fc['per_day'] / nano:.3f}" if fc["per_day"] else None,
        "days_left": fc["days_left"],
        "span_hours": fc["span_hours"],
        "forecast_days": operator_funds.FORECAST_DAYS,
        "running_low": operator_funds.running_low(fc),
    }


@router.post("/safety")
async def set_safety(payload: PauseBody, current_user: dict = Depends(verify_telegram_init_data),
                     db: AsyncSession = Depends(get_db)):
    """The owner turns the payout pause on or off; the deputy (OPS-05) can only turn it on, and the owner gets a message
    right away. A note is required (what happened / what was checked)."""
    uid = str(current_user["id"])
    owner = is_owner(uid)
    if not owner and not (payload.paused and await is_deputy(db, uid)):
        raise HTTPException(403, "owner_only")
    current = await safety.get_pause(db)
    if bool(current.get("on")) == payload.paused:
        raise HTTPException(409, "pause_unchanged")
    note = payload.note.strip()
    await safety.set_pause(db, on=payload.paused, reason="owner", by=uid, note=note)
    record_staff_action(db, "pause_on" if payload.paused else "pause_off",
                        {"waiting": await safety.waiting_count(db)}, uid, note)
    if not payload.paused:
        await resolve_open(db, "safety_limit", None, f"Pause lifted by the owner: {note}")
    await db.commit()
    who = "owner" if owner else "deputy"
    print(f"[CONTROL] {who} {uid}: payout pause {'TURNED ON' if payload.paused else 'lifted'} ({note})")
    if not owner and OWNER_ID:
        name = (await _names(db, [uid])).get(uid, uid)
        await notify_staff([OWNER_ID], Msg("ctl.pause_by_deputy", name=name, note=note[:300]))
    return await safety_dto(db, uid)

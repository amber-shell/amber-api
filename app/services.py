"""Service by link.

The executor describes a service once (what they will do, delivery form, "About the service" PDF, price, deadline)
and publishes the link `startapp=offer_<code>`. Every client who presses "Order" gets THEIR OWN deal: the service terms
+ their order description, acceptance criteria and spec, with their own number and fingerprint. The executor confirms
each order by hand: confirmation creates an escrow at AmberShell's gas expense, auto-confirmation would let anyone
drain gas with dummy orders. After that - a regular "executor invoice" deal (deposit, work, delivery...).

Rules: only the executor creates a service; the price is fixed; a service is not editable - only pause / close /
"create similar"; limits below; the link is public.
Endpoints are in app/main.py (section "Service by link"), rules and helpers are here.
"""
import hashlib
import json
import os
import secrets

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Deal, Service
from app.notifications import MINI_APP_LINK

STATUS_ACTIVE, STATUS_PAUSED, STATUS_CLOSED = "active", "paused", "closed"
OPEN_STATUSES = (STATUS_ACTIVE, STATUS_PAUSED)

MAX_OPEN_SERVICES = int(os.getenv("MAX_OPEN_SERVICES", "20"))           # open services per executor
MAX_PENDING_ORDERS = int(os.getenv("MAX_PENDING_SERVICE_ORDERS", "5"))  # orders awaiting confirmation per client (all services)
MAX_SERVICE_QUEUE = int(os.getenv("MAX_SERVICE_QUEUE", "50"))           # orders awaiting confirmation per service

# An order "in progress" (for "how many orders I take at once"): the executor confirmed and the deal is not closed
BUSY_STATUSES = ("accepted", "funded", "in_progress", "submitted", "refund_requested", "disputed",
                 "releasing", "refunding")

SERVICE_HASH_VERSION = 1


def service_link(code: str) -> str:
    return f"{MINI_APP_LINK}?startapp=offer_{code}"


def service_hash(owner_id: str, title: str, description: str | None, criteria: list, delivery_fields: list,
                 payout_units: int, fee_bps: int, work_days: int, attachment: dict | None) -> str:
    """Fingerprint of the service content: the client sends it when ordering - consent to exactly this text.
    The format must not change (like the deal terms) - only with a new SERVICE_HASH_VERSION."""
    data = {
        "v": SERVICE_HASH_VERSION,
        "owner": owner_id,
        "title": title,
        "description": description or "",
        "acceptance_criteria": list(criteria),
        "delivery_fields": list(delivery_fields),
        "payout_units": payout_units,
        "fee_bps": fee_bps,
        "work_days": work_days,
        "attachment": ({"name": attachment["name"], "size": attachment["size"], "sha256": attachment["sha256"]}
                       if attachment else None),
    }
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def new_service_code(db: AsyncSession) -> str:
    for _ in range(5):
        code = secrets.token_urlsafe(9)   # 12 characters A-Z a-z 0-9 _ - (allowed in startapp)
        if (await db.execute(select(Service.id).where(Service.code == code))).first() is None:
            return code
    raise RuntimeError("service_code_collision")


async def open_services(db: AsyncSession, owner_id: str) -> int:
    return (await db.execute(select(func.count()).select_from(Service).where(
        Service.owner_id == owner_id, Service.status.in_(OPEN_STATUSES)))).scalar_one()


async def order_counts(db: AsyncSession, service_ids: list[str]) -> dict[str, dict]:
    """Per service: awaiting confirmation / in progress / completed / total orders."""
    out = {sid: {"pending": 0, "busy": 0, "completed": 0, "total": 0} for sid in service_ids}
    if not service_ids:
        return out
    rows = (await db.execute(select(Deal.service_id, Deal.status, func.count()).where(
        Deal.service_id.in_(service_ids)).group_by(Deal.service_id, Deal.status))).all()
    for sid, status, n in rows:
        c = out[sid]
        c["total"] += n
        if status == "requested":
            c["pending"] += n
        elif status in BUSY_STATUSES:
            c["busy"] += n
        elif status == "completed":
            c["completed"] += n
    return out


def order_problem(service: Service, client_id: str, counts: dict, client_pending: int,
                  client_pending_here: int) -> str | None:
    """Whether this client may order the service now. Pure function (tests); None - yes."""
    if service.status == STATUS_CLOSED:
        return "service_closed"
    if service.status == STATUS_PAUSED:
        return "service_paused"
    if service.acceptance_criteria:
        # An old service with criteria written by the executor (now the client writes the criteria). Such services no longer
        # accept orders (orders already created are not affected) - the executor creates the service again.
        return "service_outdated"
    if service.owner_id == client_id:
        return "service_self"
    if client_pending_here:
        return "service_order_pending"      # one pending order per service
    if client_pending >= MAX_PENDING_ORDERS:
        return "service_order_limit"
    if counts["pending"] >= MAX_SERVICE_QUEUE:
        return "service_queue_full"
    if service.capacity and counts["busy"] >= service.capacity:
        return "service_busy"
    return None

import os
import re
import json
import uuid
import time
import asyncio
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import asyncpg
from fastapi import (
    FastAPI, Depends, HTTPException, WebSocket, WebSocketDisconnect, BackgroundTasks, UploadFile, File
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import delete, func, select, or_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.chain.client import get_network, make_toncenter_client
from app.chain.config import CHAIN_ENABLED, CHAIN_MODE
from app.ton_proof import NETWORK_IDS, ProofInput, TonProofError, make_tg_key_getter, verify_ton_proof
from app.chain.deal_escrow import (
    OP_ACTIVE, OP_DONE, OP_FAILED, OP_FAUCET, OP_RELAY, OP_RELEASE, OP_REFUND, OP_DEPLOY, OP_SKIPPED, OP_TOPUP,
    DealEscrowError, dev_wallet_fallback, enqueue, enqueue_cancel, enqueue_once, ensure_emergency, has_active,
    prepare_escrow, unix,
)
from app.database import engine, get_db, DATABASE_URL
from app.legal import TERMS_VERSION
from app.deal_state import (
    DEPOSIT_GRACE, DEPOSIT_TTL, WORK_CLOCK_STATUSES, WORK_STAGE_1D, WORK_STAGE_3D, WORK_STAGE_EXPIRED,
    START_REMIND_BEFORE, START_STAGE_EXPIRED,
    extend_work_deadline, load_deal_locked, reminder_stage, start_stage, start_work_clock, system_event,
    system_transition,
)
from app.models import (
    ChainOperation, Deal, User, DealEvent, Incident, Service, Staff, Upload, WalletChallenge, DEAL_NUMBER_SEQ,
)
from app.files import FileError, MAX_PDF_BYTES, check_pdf, clean_name, files_enabled, send_to_chat, store_in_channel
from app.bot_texts import lang_for, render
from app.links import has_link
from app.limits import (
    active_deals, amount_problem, customer_accept_problem, deploys_today, public_limits, DEPLOYS_PER_DAY,
    MAX_ACTIVE_DEALS,
)
from app.startup_guard import check_startup
from app.safety import get_pause
from app import ratelimit
from app import analytics, heartbeat
from app.analytics_report import router as analytics_router
from app import aml, aml_flow
from app.prohibited import PROHIBITED_KINDS, incident_kind, scan_terms
from app.notifications import send_bot_message, DEAL_UPDATED_CHANNEL, MINI_APP_LINK
from app.bot_texts import Msg
from app.schemas import (
    DealCreate, DealResponse, DealActionPayload, DepositRequestBody, DepositSignedBody, DevShift, LanguagePref, PassportPref,
    ServiceCreate, ServiceOrderBody, ServiceStatusBody, StaffAdd, TermsAccept, WalletProofBody,
)
from app.chain.config import platform_addresses
from ton_core import Address
from app.chain.escrow_reader import STATE_AWAITING_DEPOSIT, read_jetton_balance
from app.deposit import (
    DEPOSIT_TOPUP_ENABLED, RELAYS_PER_CUSTOMER_DAY, RELAYS_PER_DEAL, SEND_DEPOSIT_VALUE, TOPUP_NEED, TOPUP_VALUE, TOPUPS_PER_CUSTOMER_DAY,
    TOPUPS_PER_DEAL, DepositError, build_deposit_request, check_signed, customer_jetton_wallet, inspect_signed,
    query_expires, wallet_public_key,
)
from app.staff import (
    OWNER_ID, ROLE_ANALYST, ROLE_ARBITER, ROLE_DEPUTY, ROLE_DISPATCHER, ROLES, arbiter_ids, is_arbiter, is_owner, roles_of, staff_ids,
)
from app.control import router as control_router
from app.aml_control import router as aml_control_router
from app.sources import apply_first_source, router as sources_router
from app import passport
from app.services import (
    MAX_OPEN_SERVICES, OPEN_STATUSES as OPEN_SERVICE_STATUSES, STATUS_ACTIVE, STATUS_CLOSED, new_service_code,
    open_services, order_counts, order_problem, service_hash, service_link,
)
from app.control import IncidentNote, _load_open as control_load_open, require_dispatcher as control_require_dispatcher
from app.incidents import (
    STATUS_OPEN, digest_due, digest_text, is_urgent, notify_staff, notify_urgent, raise_incident, resolve_open,
)
from app.security import verify_telegram_init_data, validate_init_data
from app.terms import (
    TERMS_FORMAT_VERSION, USDT_UNITS, to_units, format_deal_number, canonical_terms, compute_terms_hash,
)
from app.money import MoneyError, fee_on_top, split_deal, to_units
from app.ws import WsConnectionManager


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

ENV = os.getenv("ENV", "prod")

# Can be disabled on dev (test addresses instead of wallets): REQUIRE_WALLETS=0
REQUIRE_WALLETS = os.getenv("REQUIRE_WALLETS", "1") == "1"

FEE_BPS = int(os.getenv("FEE_BPS", "100"))            # 100 = 1%
REVIEW_TTL = timedelta(days=7)                         # review deadline after work submission
REVIEW_REMIND_BEFORE = timedelta(hours=24)             # remind the customer one day before
# Revision and "Refund"
MAX_REVISIONS = 2                                      # at most 2 returns for revision
REVISION_MAX_DAYS = 30                                 # the customer sets the revision deadline: 1..30 days
REFUND_RESPONSE_TTL = timedelta(hours=48)              # "Refund": how long the executor has to respond
REFUND_REMIND_BEFORE = timedelta(hours=12)             # remind the executor 12 h before the automatic refund
# Dispute and arbiter
DISPUTE_TTL = timedelta(days=30)                       # dispute review deadline for the arbiter
DISPUTE_REMIND_BEFORE = timedelta(days=3)              # warn the arbiter 3 days before the deadline
DISPUTE_EXTEND_MAX_DAYS = 30                           # review extension at a time: 1..30 days
MAX_STATEMENTS = 5                                     # statements per party (+1 for each arbiter question)
# Addressed deal: how many unanswered addressed deals may wait on one addressee (protection against invite spam)
ADDRESSED_PENDING_LIMIT = 10
EMERGENCY_ALARM_BEFORE = timedelta(days=7)             # alarm: less than 7 days until the emergency deadline of a disputed deal
EMERGENCY_ALARM_EVERY = timedelta(days=1)              # repeat the alarm at most once a day
DISPUTE_STAGE_SOON, DISPUTE_STAGE_OVERDUE = 1, 2
SIDE_NAMES = {"customer": "Customer", "executor": "Executor"}

ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        "FRONTEND_ORIGINS", "https://amber-shell.vercel.app,http://localhost:3000"
    ).split(",")
    if o.strip()
]

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
manager = WsConnectionManager()
analytics.MANAGER = manager   # "online now" for the analytics report


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Tables are created and changed by Alembic: the container runs `alembic upgrade head` before starting the server
    # (see Dockerfile). create_all is not needed here - it cannot change existing tables.
    check_startup("BACKEND")   # SEC-12: on prod refuse to start with ENV=dev / REQUIRE_WALLETS=0 / CHAIN_MODE=simulate
    tasks = [asyncio.create_task(timeouts_loop()), asyncio.create_task(deal_updates_listener())]
    print(f"[CHAIN] mode: {CHAIN_MODE}")
    yield
    for task in tasks:
        task.cancel()


# API auto-docs (/docs, /redoc, /openapi.json) - dev environment only: on prod they would give
# strangers a ready map of all endpoints.
_API_DOCS = ENV == "dev"
app = FastAPI(title="AmberShell API", lifespan=lifespan,
              docs_url="/docs" if _API_DOCS else None, redoc_url="/redoc" if _API_DOCS else None,
              openapi_url="/openapi.json" if _API_DOCS else None)
app.include_router(control_router)   # Control section (app/control.py)
app.include_router(analytics_router)   # business analytics: report for a period (app/analytics_report.py)
app.include_router(aml_control_router)   # SEC-15: "Addresses and lists" (app/aml_control.py)
app.include_router(sources_router)   # GROW-03: sources summary (app/sources.py)


class IpRateLimit:
    """SEC-12: per-IP request rate limit (app/ratelimit.py) - for both HTTP and WebSocket connections.
    Added BEFORE CORS (i.e. inside it): otherwise the 429 response would go out without CORS headers, and the browser
    would show "Failed to fetch" instead of a clear error."""

    def __init__(self, app):
        self.app = app
        self.logged: dict[str, float] = {}

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket") or (kind == "http" and scope["method"] == "OPTIONS"):
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        ip = ratelimit.client_ip(headers, scope["client"][0] if scope.get("client") else None)
        ok, retry = ratelimit.ip_limiter.allow(ip)
        if ok and ratelimit.is_public(scope["path"]):
            ok, retry = ratelimit.public_limiter.allow(ip)
        if ok:
            return await self.app(scope, receive, send)
        now = time.monotonic()
        if now - self.logged.get(ip, 0) > 60:   # to the log - at most once a minute per address
            self.logged = {k: v for k, v in self.logged.items() if now - v < 600}
            self.logged[ip] = now
            print(f"[RATE] {ip}: too many requests ({scope['path']}), retry in {retry} sec")
        if kind == "websocket":
            await receive()   # websocket.connect - rejected before accept
            return await send({"type": "websocket.close", "code": 4429})
        response = JSONResponse({"detail": "rate_limited"}, status_code=429, headers={"Retry-After": str(retry)})
        return await response(scope, receive, send)


app.add_middleware(IpRateLimit)   # before CORS: CORS stays the outer layer and signs the 429 responses too

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    from_statuses: frozenset
    # who is allowed: customer / executor / party (either side) / arbiter /
    # creator (deal creator) / invitee (invited party - responds to the link) - GROW-01
    role: str
    to_status: str | None   # None - the status does not change (deadline extension etc.), the event is still written to the log
    notify: str        # whom to notify: customer / executor / other / parties / none / creator / invitee
    text: str          # bot message key in app/bot_texts.py (deal.<action>); '' - messages are in the action code


TRANSITIONS = {
    # GROW-01: before the deposit the roles are "creator" and "invitee". Created by the customer - the executor responds;
    # created by the executor ("invoice") - the customer responds. The creator confirms, declines and cancels before the deposit.
    "request": Rule(frozenset({"created"}), "invitee", "requested", "creator",
                    "deal.request"),
    "accept": Rule(frozenset({"requested"}), "creator", "accepted", "invitee",
                   "deal.accept"),
    "decline": Rule(frozenset({"requested"}), "creator", "created", "invitee",
                    "deal.decline"),
    "cancel": Rule(frozenset({"created", "requested", "accepted"}), "creator", "cancelled", "invitee",
                   "deal.cancel"),
    # Addressed deal: the addressee declines the offer - the deal closes (without the addressee it is not needed)
    "reject": Rule(frozenset({"created"}), "invitee", "cancelled", "creator",
                   "deal.reject"),
    # Service by link: the client withdraws their order while the executor has not confirmed it (no gas spent yet)
    "cancel_order": Rule(frozenset({"requested"}), "invitee", "cancelled", "creator",
                         "deal.cancel_order"),
    "start": Rule(frozenset({"funded"}), "executor", "in_progress", "customer",
                  "deal.start"),
    # Work may also be submitted in response to "Refund" (refund_requested) - then the refund request is dropped
    "submit": Rule(frozenset({"in_progress", "refund_requested"}), "executor", "submitted", "customer",
                   "deal.submit"),
    "approve": Rule(frozenset({"submitted"}), "customer", "releasing", "executor",
                    "deal.approve"),
    # Dispute - available to both parties from "Funded". A reason is required.
    "dispute": Rule(frozenset({"funded", "in_progress", "submitted"}), "party", "disputed", "other",
                    "deal.dispute"),
    # --- Work deadline extension. The status does not change.
    # Customer - in one tap, without the executor's consent (an extension always favours the executor).
    # Also during "Refund" - then the request is dropped and the deal returns to in_progress.
    "extend": Rule(frozenset(WORK_CLOCK_STATUSES) | {"refund_requested"}, "customer", None, "executor",
                   "deal.extend"),
    # The executor can only ask; the customer decides
    "request_extension": Rule(frozenset(WORK_CLOCK_STATUSES), "executor", None, "customer",
                              "deal.request_extension"),
    "approve_extension": Rule(frozenset(WORK_CLOCK_STATUSES), "customer", None, "executor",
                              "deal.approve_extension"),
    "decline_extension": Rule(frozenset(WORK_CLOCK_STATUSES), "customer", None, "executor",
                              "deal.decline_extension"),
    # --- Revision, executor withdrawal, "Refund" after the deadline
    "revision": Rule(frozenset({"submitted"}), "customer", "in_progress", "executor",
                     "deal.revision"),
    # The executor leaves the deal before submitting -> the customer gets all the money back (no fee)
    "withdraw": Rule(frozenset({"funded", "in_progress", "refund_requested"}), "executor", "refunding", "customer",
                     "deal.withdraw"),
    # The executor did not press "Start" within 24 h after "Funded" -> the customer refunds immediately, no dispute
    # (there is no automatic refund - the customer may also wait)
    "refund_not_started": Rule(frozenset({"funded"}), "customer", "refunding", "executor",
                               "deal.refund_not_started"),
    # The work deadline passed, the work is not submitted -> the customer requests a refund; the executor has 48 h to respond
    "request_refund": Rule(frozenset(WORK_CLOCK_STATUSES), "customer", "refund_requested", "executor",
                           "deal.request_refund"),
    "accept_refund": Rule(frozenset({"refund_requested"}), "executor", "refunding", "customer",
                          "deal.accept_refund"),
    # Executor objection -> dispute
    "object": Rule(frozenset({"refund_requested"}), "executor", "disputed", "customer",
                   "deal.object"),
    # --- Dispute. Party statements (up to 5 each, +1 for each arbiter question to that party)
    "statement": Rule(frozenset({"disputed"}), "party", None, "other",
                      "deal.statement"),
    # An arbiter takes the case ("Take the case" button); the owner may take the case or hand it to another arbiter
    "take_case": Rule(frozenset({"disputed"}), "arbiter", None, "parties",
                      "deal.take_case"),
    "assign_case": Rule(frozenset({"disputed"}), "arbiter", None, "none", ""),
    # Arbiter question to a party (or both): messages to the addressees are built in the action code
    "ask_question": Rule(frozenset({"disputed"}), "arbiter", None, "none", ""),
    "extend_review": Rule(frozenset({"disputed"}), "arbiter", None, "parties",
                          "deal.extend_review"),
    # All-or-nothing decision with a required justification (both parties see it)
    "resolve_release": Rule(frozenset({"disputed"}), "arbiter", "releasing", "parties",
                            "deal.resolve_release"),
    "resolve_refund": Rule(frozenset({"disputed"}), "arbiter", "refunding", "parties",
                           "deal.resolve_refund"),
}

# Party actions after which the money returns to the customer (reason optional)
REFUND_ACTIONS = {"withdraw", "accept_refund", "refund_not_started"}
# All actions after which money moves: on chain - a worker operation, in simulate - a simulation
PAYOUT_RELEASE_ACTIONS = {"approve", "resolve_release"}
PAYOUT_REFUND_ACTIONS = REFUND_ACTIONS | {"resolve_refund"}
# Arbiter actions on a case: only the arbiter who took the case
ARBITER_CASE_ACTIONS = {"ask_question", "extend_review", "resolve_release", "resolve_refund"}
# Statuses funded, funding, completed, refunded are set only by the system (blockchain watcher,
# timeouts, dev simulation), never by a user.

# Actions where the user explicitly agrees to the terms (terms_hash required in the request body)
TERMS_CONSENT_ACTIONS = {"request", "accept"}
# GROW-01: for a deal created by the executor these actions have their own bot text (key + "_x"), if present
CREATOR_TEXT_ACTIONS = {"accept", "decline", "cancel"}


def creator_role(deal: Deal) -> str:
    return deal.created_by or "customer"


def invitee_role(deal: Deal) -> str:
    return "executor" if creator_role(deal) == "customer" else "customer"


def invitee_id(deal: Deal) -> str | None:
    return deal.executor_id if invitee_role(deal) == "executor" else deal.customer_id


def set_invitee(deal: Deal, uid: str | None) -> None:
    if invitee_role(deal) == "executor":
        deal.executor_id = uid
    else:
        deal.customer_id = uid


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

# send_bot_message lives in app/notifications.py (the operator worker uses it too)

async def notify_user(user_id: str | None, deal_id: str, text: "Msg | str"):
    if not user_id:
        return
    try:
        await manager.send_to_user(user_id, {"event": "deal_updated", "deal_id": deal_id})
    except Exception as e:
        print("[WS] send failed:", e)
    await send_bot_message(user_id, text, deal_id)


async def ws_ping(user_ids, deal_id: str):
    """Only "refresh the screen" (no bot message)."""
    for user_id in {u for u in user_ids if u}:
        try:
            await manager.send_to_user(user_id, {"event": "deal_updated", "deal_id": deal_id})
        except Exception as e:
            print("[WS] send failed:", e)


async def push_deal_updated(deal_id: str):
    """Signal from another process (the worker changed a deal): refresh the screens of the participants and the case arbiter."""
    async with SessionLocal() as db:
        deal = await db.get(Deal, deal_id)
        if not deal:
            return
        watchers = [deal.customer_id, deal.executor_id, deal.arbiter_id]
    await ws_ping(watchers, deal_id)


async def notify_arbiters_new_dispute(deal_id: str, text: "Msg | str"):
    """New dispute: a message to all arbiters except the parties of this deal (they may not decide it)."""
    async with SessionLocal() as db:
        deal = await db.get(Deal, deal_id)
        if not deal:
            return
        parties = {deal.customer_id, deal.executor_id}
        targets = [a for a in await arbiter_ids(db) if a not in parties]
    for user_id in targets:
        await notify_user(user_id, deal_id, text)


async def deal_updates_listener():
    """Listens to the Postgres channel deal_updated (pg_notify from the worker) and forwards events to WebSocket.

    A separate asyncpg connection (not from the SQLAlchemy pool): LISTEN holds the connection all the time.
    If the connection drops - reconnect after 5 sec; signals missed meanwhile are harmless:
    the frontend rereads the deal on every socket reconnect and on button presses.
    """
    dsn = DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")

    def on_notify(_conn, _pid, _channel, payload):
        asyncio.create_task(push_deal_updated(payload))

    while True:
        conn = None
        try:
            conn = await asyncpg.connect(dsn)
            await conn.add_listener(DEAL_UPDATED_CHANNEL, on_notify)
            while not conn.is_closed():
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("[LISTEN] deal_updated error:", e)
        finally:
            if conn is not None and not conn.is_closed():
                await conn.close()
        await asyncio.sleep(5)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def fmt_amount(value) -> str:
    """Decimal -> string without trailing zeros: 100.000000 -> '100', 12.50 -> '12.5'."""
    return format(Decimal(value).normalize(), "f")


# Fee and executor payout - app/money.py (split_deal, deal_money): two models - "fee on top" (v3, new
# deals, exact fee_amount) and "from the amount" (old deals, fee_bps of the deposit). Integer units, no float.


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None   # naive UTC in the database


def human_dt(dt: datetime) -> str:
    """Date for bot messages (the user's time zone is unknown - write UTC explicitly)."""
    return dt.strftime("%d.%m.%Y %H:%M UTC")


def user_dto(u: User | None):
    if not u:
        return None
    return {"first_name": u.first_name, "username": u.username, "photo_url": u.photo_url}




async def upsert_user(db: AsyncSession, user_data: dict) -> User:
    telegram_id = str(user_data["id"])
    user = await db.get(User, telegram_id)
    if not user:
        user = User(
            telegram_id=telegram_id,
            first_name=user_data.get("first_name"),
            username=user_data.get("username"),
            photo_url=user_data.get("photo_url"),
            language_code=user_data.get("language_code"),
        )
        await apply_first_source(db, user, user_data.get("_start_param"))   # GROW-03: where the user came from (once)
        db.add(user)
    else:
        user.first_name = user_data.get("first_name", user.first_name)
        user.username = user_data.get("username", user.username)
        user.photo_url = user_data.get("photo_url", user.photo_url)
        user.language_code = user_data.get("language_code", user.language_code)
    await db.flush()   # not commit: otherwise the deal row lock would be released
    await analytics.mark_seen(db, user)   # business analytics: last visit and "seen on this day"
    return user


async def get_deal_locked(db: AsyncSession, deal_id: str) -> Deal:
    """Loads the deal and locks its row until commit/rollback."""
    deal = await load_deal_locked(db, deal_id)
    if not deal:
        raise HTTPException(404, "Deal not found")
    return deal


# system_transition lives in app/deal_state.py (the operator worker uses it too)


def _clear_extension_request(deal: Deal) -> None:
    deal.extension_request_days = None
    deal.extension_request_reason = None
    deal.extension_requested_at = None


# Which event details to show to participants (the rest of details is for internal audit only)
PUBLIC_EVENT_DETAILS = {"terms_hash", "tx_hash", "simulated", "reason", "extra_days", "work_link", "escrow_address",
                        "work", "days", "deadline", "hours", "revision", "text", "links", "addressee"}


def event_dto(e: DealEvent, deal: Deal, names: dict[str, str], show_staff_names: bool = False) -> dict:
    """Log entry for the frontend.

    The name is shown only for current participants and the system. If an executor responded
    and the customer declined them, the new executor does not need to see who it was: the name is hidden.
    The arbiter's name is visible only to arbiters (parties just see "Arbiter" - protects staff from pressure).
    """
    if e.actor_id is None:
        actor_name = None
    elif e.actor_role == ROLE_ARBITER:
        actor_name = names.get(e.actor_id) if show_staff_names else None
    elif e.actor_id in (deal.customer_id, deal.executor_id):
        actor_name = names.get(e.actor_id)
    else:
        actor_name = None
    details = {k: v for k, v in (e.details or {}).items() if k in PUBLIC_EVENT_DETAILS}
    return {
        "id": e.id,
        "action": e.action,
        "at": iso(e.created_at),
        "actor_role": e.actor_role,
        "actor_name": actor_name,
        "is_former_participant": e.actor_role in ("customer", "executor") and e.actor_id is not None
                                 and actor_name is None,
        "from_status": e.from_status,
        "to_status": e.to_status,
        "details": details,
    }


def display_name(u: User) -> str:
    return f"@{u.username}" if u.username else (u.first_name or "Telegram user")


async def user_names(db: AsyncSession, ids) -> dict[str, str]:
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    users = (await db.execute(select(User).where(User.telegram_id.in_(ids)))).scalars().all()
    return {u.telegram_id: display_name(u) for u in users}


# ---------------------------------------------------------------------------
# Dispute
# ---------------------------------------------------------------------------

def statement_usage(rows) -> dict:
    """How many statements each party has filed and how many it may: 5 + one for each arbiter question to it.
    rows - log events (action, actor_role, details are needed)."""
    usage = {side: {"used": 0, "limit": MAX_STATEMENTS} for side in ("customer", "executor")}
    for e in rows:
        if e.action == "statement" and e.actor_role in usage:
            usage[e.actor_role]["used"] += 1
        elif e.action == "ask_question":
            addressee = (e.details or {}).get("addressee")
            for side in usage:
                if addressee in (side, "both"):
                    usage[side]["limit"] += 1
    return usage


def dispute_stage(deadline: datetime, now: datetime) -> int:
    if deadline <= now:
        return DISPUTE_STAGE_OVERDUE
    if deadline - now <= DISPUTE_REMIND_BEFORE:
        return DISPUTE_STAGE_SOON
    return 0


async def open_dispute(db: AsyncSession, deal: Deal, now: datetime, opened_by: str) -> None:
    """The deal goes into dispute: 30 days for the arbiter, the escrow emergency deadline - no earlier than "now + 60 days".

    ensure_emergency raises the target to (review deadline + 30 days) = now + 60 days if the current one is lower:
    this is the rule "max(current, now + 60 days)"."""
    deal.dispute_opened_at = now
    deal.dispute_opened_by = opened_by
    deal.dispute_deadline = now + DISPUTE_TTL
    deal.dispute_reminder_stage = 0
    deal.arbiter_id = None
    _clear_extension_request(deal)
    deal.refund_deadline = None
    if CHAIN_ENABLED and deal.escrow_address:
        await ensure_emergency(db, deal, deal.dispute_deadline)


def new_dispute_text(deal: Deal) -> Msg:
    # "staff" - the dispute was opened by a staff member who rejected a suspicious payout ("Trust and payout review")
    side = deal.dispute_opened_by if deal.dispute_opened_by in (*SIDE_NAMES, "staff") else "unknown"
    return Msg("arb.new_dispute", title=deal.title, number=format_deal_number(deal.number, deal.created_at),
               amount=fmt_amount(deal.amount), side=Msg(f"side_l.{side}"))


# ---------------------------------------------------------------------------
# Payouts (simulate mode)
# ---------------------------------------------------------------------------

async def start_payout(deal_id: str, kind: str):
    """Simulated payout (CHAIN_MODE=simulate only). kind: 'release' (to the executor) or 'refund' (to the customer).

    In chain mode a worker operation (release/refund) is enqueued instead, and the final status
    completed/refunded is set by the worker after reading the escrow. Here, on dev, confirmation is simulated after 3 seconds.
    """
    if ENV != "dev":
        print(f"[PAYOUT] TODO (stage 3): {kind} for deal {deal_id}")
        return

    await asyncio.sleep(3)
    expected = "releasing" if kind == "release" else "refunding"
    final = "completed" if kind == "release" else "refunded"

    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != expected:
            return
        customer_id, executor_id, title = deal.customer_id, deal.executor_id, deal.title
        _, payout = split_deal(deal)
        system_transition(db, deal, f"{kind}_confirmed", final)
        await db.commit()

    if kind == "release":
        await notify_user(executor_id, deal_id, Msg("pay.released_executor", title=title, payout=payout))
        await notify_user(customer_id, deal_id, Msg("pay.released_customer", title=title))
    else:
        await notify_user(customer_id, deal_id, Msg("pay.refunded_customer", title=title))
        await notify_user(executor_id, deal_id, Msg("pay.refunded_executor", title=title))


# ---------------------------------------------------------------------------
# Timeouts
# ---------------------------------------------------------------------------

async def expire_deposit(deal_id: str):
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        cutoff = datetime.utcnow() - DEPOSIT_GRACE
        if deal.status != "accepted" or not deal.deposit_deadline or deal.deposit_deadline > cutoff:
            return   # the status changed meanwhile (e.g. a deposit arrived)
        customer_id, executor_id, title = deal.customer_id, deal.executor_id, deal.title
        system_transition(db, deal, "deposit_timeout", "cancelled")
        if CHAIN_ENABLED and deal.escrow_address:
            # The escrow is closed too. A payment "in flight" will not be lost: if the deposit arrives before Cancel, the escrow is
            # FUNDED and rejects the cancel - the worker sees this and enqueues Refund; if later - the escrow returns it itself.
            await enqueue_cancel(db, deal.id)
        await db.commit()

    text = Msg("time.deposit_timeout", title=title)
    await notify_user(customer_id, deal_id, text)
    await notify_user(executor_id, deal_id, text)


async def remind_review(deal_id: str):
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "submitted" or deal.review_reminded:
            return
        deal.review_reminded = True
        customer_id, title = deal.customer_id, deal.title
        await db.commit()

    await notify_user(customer_id, deal_id, Msg("time.review_reminder", title=title))


# Text keys in app/bot_texts.py
WORK_REMINDER_TEXT = {
    WORK_STAGE_3D: "time.work_3d",
    WORK_STAGE_1D: "time.work_1d",
    WORK_STAGE_EXPIRED: "time.work_expired",
}


async def remind_work(deal_id: str):
    """Work deadline reminder (3 days before, 1 day before, at expiry). Only one is sent -
    the latest due one: if the server was down for two days, there is no need to send a pile of stale reminders."""
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status not in WORK_CLOCK_STATUSES or not deal.work_deadline:
            return
        stage = reminder_stage(deal.work_deadline, datetime.utcnow())
        if stage <= deal.work_reminder_stage:
            return
        deal.work_reminder_stage = stage
        customer_id, executor_id, title, deadline = deal.customer_id, deal.executor_id, deal.title, deal.work_deadline
        await db.commit()

    await notify_user(executor_id, deal_id, Msg(WORK_REMINDER_TEXT[stage], title=title, deadline=human_dt(deadline)))
    if stage == WORK_STAGE_EXPIRED:
        # To the customer - only at expiry: extend the deadline or "Refund"
        await notify_user(customer_id, deal_id, Msg("time.work_expired_customer", title=title))


async def remind_start(deal_id: str):
    """Start deadline (24 h after "Funded"): 6 h before - a reminder to the executor; at expiry -
    to both parties (customer: can refund with a button; executor: the customer can now refund)."""
    now = datetime.utcnow()
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "funded" or not deal.start_deadline:
            return
        stage = start_stage(deal.start_deadline, now)
        if stage <= deal.start_reminder_stage:
            return
        deal.start_reminder_stage = stage
        customer_id, executor_id, title, deadline = deal.customer_id, deal.executor_id, deal.title, deal.start_deadline
        await db.commit()
    if stage == START_STAGE_EXPIRED:
        await notify_user(customer_id, deal_id, Msg("time.start_expired_customer", title=title))
        await notify_user(executor_id, deal_id, Msg("time.start_expired_executor", title=title))
    else:
        await notify_user(executor_id, deal_id, Msg("time.start_reminder", title=title, deadline=human_dt(deadline)))


async def remind_refund(deal_id: str):
    """"Refund": remind the executor 12 h before the automatic refund."""
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "refund_requested" or deal.refund_reminded or not deal.refund_deadline:
            return
        deal.refund_reminded = True
        executor_id, title, deadline = deal.executor_id, deal.title, deal.refund_deadline
        await db.commit()
    await notify_user(executor_id, deal_id, Msg("time.refund_reminder", title=title, deadline=human_dt(deadline)))


async def auto_refund(deal_id: str):
    """The executor did not respond to "Refund" within 48 h -> refund to the customer."""
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "refund_requested" or not deal.refund_deadline or deal.refund_deadline > datetime.utcnow():
            return
        customer_id, executor_id, title, amount = deal.customer_id, deal.executor_id, deal.title, fmt_amount(deal.amount)
        system_transition(db, deal, "refund_timeout", "refunding")
        if CHAIN_ENABLED:
            enqueue(db, deal.id, OP_REFUND)
        await db.commit()

    await notify_user(customer_id, deal_id, Msg("time.auto_refund_customer", title=title, amount=amount))
    await notify_user(executor_id, deal_id, Msg("time.auto_refund_executor", title=title))
    if not CHAIN_ENABLED:
        await start_payout(deal_id, "refund")


async def remind_dispute(deal_id: str):
    """Dispute review deadline: warn the case arbiter and the owner 3 days before and at expiry."""
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "disputed" or not deal.dispute_deadline:
            return
        stage = dispute_stage(deal.dispute_deadline, datetime.utcnow())
        if stage <= deal.dispute_reminder_stage:
            return
        deal.dispute_reminder_stage = stage
        title, deadline, number = deal.title, deal.dispute_deadline, format_deal_number(deal.number, deal.created_at)
        targets = {deal.arbiter_id, OWNER_ID}
        assigned = bool(deal.arbiter_id)
        await db.commit()
    key = "time.dispute_overdue" if stage == DISPUTE_STAGE_OVERDUE else "time.dispute_soon"
    text = Msg(key if assigned else f"{key}_free", title=title, number=number, deadline=human_dt(deadline))
    for user_id in targets:
        if user_id:
            await notify_user(user_id, deal_id, text)


async def emergency_alarm(deal_id: str):
    """Alarm: less than 7 days until the escrow emergency deadline of a disputed deal (the extension did not reach the escrow?).
    Otherwise the customer could take the money back "by emergency" in the middle of a dispute. Raised as the
    `emergency_low` incident in Control (urgent: immediate message to dispatchers, at most once an hour)."""
    now = datetime.utcnow()
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "disputed" or not deal.emergency_at or deal.emergency_at >= unix(now + EMERGENCY_ALARM_BEFORE):
            return
        if deal.emergency_alarmed_at and deal.emergency_alarmed_at > now - EMERGENCY_ALARM_EVERY:
            return
        deal.emergency_alarmed_at = now
        emergency, target = deal.emergency_at, deal.emergency_target
        when = human_dt(datetime.fromtimestamp(emergency, timezone.utc).replace(tzinfo=None))
        _, created = await raise_incident(db, "emergency_low", deal_id, {
            "emergency_at": emergency, "emergency_human": when, "emergency_target": target,
        })
        await db.commit()
    print(f"[ALARM] deal {deal_id}: escrow emergency deadline {when}, target {target}")
    if created and is_urgent("emergency_low"):
        await notify_urgent(SessionLocal, "emergency_low")


async def resolve_emergency_alarms():
    """emergency_low incidents close themselves when the deal leaves the dispute or the escrow emergency deadline is moved."""
    threshold = unix(datetime.utcnow() + EMERGENCY_ALARM_BEFORE)
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(Incident.deal_id, Deal.status, Deal.emergency_at).join(Deal, Deal.id == Incident.deal_id)
            .where(Incident.kind == "emergency_low", Incident.status == STATUS_OPEN)
        )).all()
        changed = False
        for deal_id, status, emergency in rows:
            if status != "disputed" or (emergency or 0) >= threshold:
                changed |= await resolve_open(db, "emergency_low", deal_id,
                                              "The deal left the dispute or the escrow emergency deadline was moved.")
        if changed:
            await db.commit()


async def send_digest():
    """Daily Control digest for dispatchers: one message a day,
    only if there are open problems. The "sent today" mark is in the database (a restart does not duplicate it)."""
    async with SessionLocal() as db:
        counts = await digest_due(db)
        ids = await staff_ids(db, ROLE_DISPATCHER) if counts else []
        await db.commit()
    if counts:
        print(f"[CONTROL] daily digest: {counts}")
        await notify_staff(ids, digest_text(counts))


async def backfill_dispute(deal_id: str):
    """Disputes without a review deadline: set a 30-day deadline from now and move
    the escrow emergency deadline. Fires once per deal."""
    now = datetime.utcnow()
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "disputed" or deal.dispute_opened_at is not None:
            return
        opened = (await db.execute(
            select(DealEvent).where(DealEvent.deal_id == deal.id, DealEvent.to_status == "disputed",
                                    DealEvent.from_status != "disputed")
            .order_by(DealEvent.id.desc()).limit(1)
        )).scalar_one_or_none()
        deal.dispute_opened_at = opened.created_at if opened else deal.status_changed_at
        deal.dispute_opened_by = opened.actor_role if opened and opened.actor_role in SIDE_NAMES else None
        deal.dispute_deadline = now + DISPUTE_TTL
        deal.dispute_reminder_stage = 0
        if CHAIN_ENABLED and deal.escrow_address:
            await ensure_emergency(db, deal, deal.dispute_deadline)
        system_event(db, deal, "dispute_review_started", {"deadline": iso(deal.dispute_deadline)})
        text = new_dispute_text(deal)
        await db.commit()
    await notify_arbiters_new_dispute(deal_id, text)


async def auto_approve(deal_id: str):
    async with SessionLocal() as db:
        deal = await get_deal_locked(db, deal_id)
        if deal.status != "submitted" or not deal.review_deadline or deal.review_deadline > datetime.utcnow():
            return
        customer_id, executor_id, title = deal.customer_id, deal.executor_id, deal.title
        _, payout = split_deal(deal)
        system_transition(db, deal, "auto_approve", "releasing")
        if CHAIN_ENABLED:
            enqueue(db, deal.id, OP_RELEASE)
        await db.commit()

    await notify_user(customer_id, deal_id, Msg("time.auto_approve_customer", title=title))
    await notify_user(executor_id, deal_id, Msg("time.auto_approve_executor", title=title, payout=payout))
    if not CHAIN_ENABLED:
        await start_payout(deal_id, "release")


async def process_timeouts():
    now = datetime.utcnow()
    async with SessionLocal() as db:
        expired = (await db.execute(
            select(Deal.id).where(Deal.status == "accepted",
                                  Deal.deposit_deadline < now - DEPOSIT_GRACE)
        )).scalars().all()
        overdue = (await db.execute(
            select(Deal.id).where(Deal.status == "submitted", Deal.review_deadline < now)
        )).scalars().all()
        to_remind = (await db.execute(
            select(Deal.id).where(Deal.status == "submitted",
                                  Deal.review_reminded.is_(False),
                                  Deal.review_deadline >= now,
                                  Deal.review_deadline < now + REVIEW_REMIND_BEFORE)
        )).scalars().all()
        refund_overdue = (await db.execute(
            select(Deal.id).where(Deal.status == "refund_requested", Deal.refund_deadline < now)
        )).scalars().all()
        refund_remind = (await db.execute(
            select(Deal.id).where(Deal.status == "refund_requested",
                                  Deal.refund_reminded.is_(False),
                                  Deal.refund_deadline >= now,
                                  Deal.refund_deadline < now + REFUND_REMIND_BEFORE)
        )).scalars().all()
        # Work deadline: candidates - less than 3 days left and not all reminders sent yet
        work_remind = (await db.execute(
            select(Deal.id).where(Deal.status.in_(WORK_CLOCK_STATUSES),
                                  Deal.work_deadline.is_not(None),
                                  Deal.work_reminder_stage < WORK_STAGE_EXPIRED,
                                  Deal.work_deadline < now + timedelta(days=3))
        )).scalars().all()
        # Start deadline: <= 6 h left or passed, and not all messages sent yet
        start_remind = (await db.execute(
            select(Deal.id).where(Deal.status == "funded",
                                  Deal.start_deadline.is_not(None),
                                  Deal.start_reminder_stage < START_STAGE_EXPIRED,
                                  Deal.start_deadline < now + START_REMIND_BEFORE)
        )).scalars().all()
        # Disputes
        dispute_backfill = (await db.execute(
            select(Deal.id).where(Deal.status == "disputed", Deal.dispute_opened_at.is_(None))
        )).scalars().all()
        dispute_remind = (await db.execute(
            select(Deal.id).where(Deal.status == "disputed",
                                  Deal.dispute_deadline.is_not(None),
                                  Deal.dispute_reminder_stage < DISPUTE_STAGE_OVERDUE,
                                  Deal.dispute_deadline < now + DISPUTE_REMIND_BEFORE)
        )).scalars().all()
        emergency_low = []
        if CHAIN_ENABLED:
            emergency_low = (await db.execute(
                select(Deal.id).where(Deal.status == "disputed",
                                      Deal.emergency_at.is_not(None),
                                      Deal.emergency_at < unix(now + EMERGENCY_ALARM_BEFORE),
                                      or_(Deal.emergency_alarmed_at.is_(None),
                                          Deal.emergency_alarmed_at < now - EMERGENCY_ALARM_EVERY))
            )).scalars().all()

    # Each operation locks the deal again and rechecks the condition, so it is safe on retries
    for deal_id in expired:
        await expire_deposit(deal_id)
    for deal_id in to_remind:
        await remind_review(deal_id)
    for deal_id in work_remind:
        await remind_work(deal_id)
    for deal_id in start_remind:
        await remind_start(deal_id)
    for deal_id in overdue:
        await auto_approve(deal_id)
    for deal_id in refund_remind:
        await remind_refund(deal_id)
    for deal_id in refund_overdue:
        await auto_refund(deal_id)
    for deal_id in dispute_backfill:
        await backfill_dispute(deal_id)
    for deal_id in dispute_remind:
        await remind_dispute(deal_id)
    for deal_id in emergency_low:
        await emergency_alarm(deal_id)
    # Control section
    await resolve_emergency_alarms()
    await send_digest()


async def timeouts_loop():
    while True:
        try:
            await process_timeouts()
        except Exception as e:
            print("[TIMEOUTS] error:", e)
        try:
            # OPS-04: the web API writes its own mark and watches the worker and the watcher
            await heartbeat.beat(SessionLocal, "backend")
            await heartbeat.check(SessionLocal, ("worker", "watcher"))
            await heartbeat.check_backup(SessionLocal)   # OPS-02: whether database copies are fresh
        except Exception as e:
            print("[HEARTBEAT] error:", e)
        try:
            await analytics.sample_online(SessionLocal, manager)   # online sample every 5 minutes
        except Exception as e:
            print("[ANALYTICS] error:", e)
        await asyncio.sleep(60)


@app.get("/api/health")
async def api_health(db: AsyncSession = Depends(get_db)):
    """OPS-04: for an external monitor (UptimeRobot, Healthchecks.io...). 200 - all services are reporting, 503 - someone has
    been silent longer than HEARTBEAT_STALE_MINUTES or the database is unavailable. No auth; only mark ages are exposed."""
    try:
        result = await heartbeat.health(db)
    except Exception as e:
        print(f"[HEALTH] database unavailable: {type(e).__name__}")
        return JSONResponse({"ok": False, "error": "database"}, status_code=503)
    return JSONResponse(result, status_code=200 if result["ok"] else 503)


# ---------------------------------------------------------------------------
# REST: wallet (binding only with ton_proof)
# ---------------------------------------------------------------------------

WALLET_CHALLENGE_TTL = timedelta(minutes=10)


def ton_proof_domains() -> set[str]:
    """Domains accepted for ton_proof: hosts of FRONTEND_ORIGINS (this environment's frontend origins).
    TONCONNECT_DOMAINS (comma-separated) - to set them explicitly."""
    explicit = [d.strip() for d in os.getenv("TONCONNECT_DOMAINS", "").split(",") if d.strip()]
    if explicit:
        return set(explicit)
    return {re.sub(r"^https?://", "", o).rstrip("/") for o in ALLOWED_ORIGINS}


def wallet_display(address) -> str:
    """User wallet address in the usual form: user-friendly, non-bounceable, with the testnet flag."""
    return address.to_str(is_user_friendly=True, is_url_safe=True, is_bounceable=False,
                          is_test_only=get_network() == "testnet")


@app.get("/api/wallet")
async def get_wallet(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    user = await db.get(User, str(current_user["id"]))
    return {"address": user.wallet_address if user else None,
            "bound_at": iso(user.wallet_bound_at) if user else None,
            "network": NETWORK_IDS[get_network()]}


@app.get("/api/wallet/balance")
async def wallet_balance(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """How much USDT and TON is on the confirmed wallet: in the "Accept" window the customer sees whether there is
    enough for the deposit and can switch wallets BEFORE its address goes into the escrow. Chain mode only."""
    user = await db.get(User, str(current_user["id"]))
    if not CHAIN_ENABLED or not user or not user.wallet_address:
        return {"available": False}
    try:
        owner = Address(user.wallet_address)
        async with make_toncenter_client() as client:
            _, usdt = await customer_usdt(client, owner)
            ton = (await client.get_info(owner)).balance
    except Exception as e:
        print(f"[WALLET] balance {user.telegram_id}: network unavailable: {type(e).__name__}: {e}")
        return {"available": False}
    return {"available": True, "address": user.wallet_address,
            "usdt": fmt_amount(Decimal(usdt) / Decimal(USDT_UNITS)), "ton": f"{ton / 1e9:.3f}".rstrip("0").rstrip(".")}


@app.post("/api/wallet/challenge")
async def wallet_challenge(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """One-time payload for ton_proof: the frontend passes it to the wallet on connect (setConnectRequestParameters)."""
    user = await upsert_user(db, current_user)
    now = datetime.utcnow()
    await db.execute(delete(WalletChallenge).where(WalletChallenge.expires_at <= now))   # clean up old ones
    payload = secrets.token_hex(32)
    db.add(WalletChallenge(payload=payload, telegram_id=user.telegram_id, created_at=now,
                           expires_at=now + WALLET_CHALLENGE_TTL))
    await db.commit()
    return {"payload": payload, "expires_in": int(WALLET_CHALLENGE_TTL.total_seconds())}


@app.post("/api/wallet/proof")
async def wallet_proof(
    body: WalletProofBody,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Bind a wallet via ton_proof. First the signature check (a failure does not consume the payload - it lives until
    expiry), then the atomic consumption of the payload (DELETE ... RETURNING: a second request with the same payload fails)."""
    uid = str(current_user["id"])
    proof = ProofInput(
        address=body.address, network=body.network, timestamp=body.proof.timestamp,
        domain_value=body.proof.domain.value, domain_length=body.proof.domain.lengthBytes,
        signature_b64=body.proof.signature, payload=body.proof.payload, state_init_b64=body.proof.state_init,
        public_key_hex=body.public_key,
    )

    async def tg_key(address):   # Telegram wallet: the key only from the network (get_public_key)
        async with make_toncenter_client() as client:
            return await make_tg_key_getter(client)(address)

    try:
        address = await verify_ton_proof(proof, expected_network=get_network(), allowed_domains=ton_proof_domains(),
                                         now=int(time.time()), tg_public_key_getter=tg_key)
    except TonProofError as e:
        raise HTTPException(400, f"wallet_proof_{e}")
    consumed = (await db.execute(
        delete(WalletChallenge).where(WalletChallenge.payload == body.proof.payload,
                                      WalletChallenge.telegram_id == uid,
                                      WalletChallenge.expires_at > datetime.utcnow())
        .returning(WalletChallenge.payload)
    )).first()
    if consumed is None:
        raise HTTPException(400, "wallet_proof_challenge")   # the payload belongs to someone else, expired or is already used
    # SEC-15: in enforce the wallet is checked before binding, a red one is not bound (the payload is not consumed);
    # in monitor - the check runs after the response, log only (also warms the cache for "Accept")
    if aml.enforced():
        result = await aml_flow.binding_check(SessionLocal, wallet_display(address), uid)
        if result is not None and result.level == aml.RED:
            raise HTTPException(403, "wallet_aml_rejected")
    elif aml.enabled():
        background.add_task(aml_flow.binding_check, SessionLocal, wallet_display(address), uid)
    user = await upsert_user(db, current_user)
    user.wallet_address = wallet_display(address)
    user.wallet_bound_at = datetime.utcnow()
    await db.commit()
    print(f"[WALLET] {uid} bound wallet {user.wallet_address}")
    return {"success": True, "address": user.wallet_address}


@app.delete("/api/wallet")
async def unbind_wallet(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Unbind the wallet. Allowed at any time: the addresses of accepted deals are already stored in their escrows."""
    user = await upsert_user(db, current_user)
    user.wallet_address, user.wallet_bound_at = None, None
    await db.commit()
    return {"success": True}


# ---------------------------------------------------------------------------
# REST: deals
# ---------------------------------------------------------------------------

async def alarm_deploy_limit() -> None:
    """SEC-04: the daily escrow cap is reached - critical incident (own transaction: this request is about to roll back)."""
    async with SessionLocal() as s:
        _, created = await raise_incident(s, "deploy_daily_limit", None, {"limit": DEPLOYS_PER_DAY})
        await s.commit()
    print(f"[LIMITS] ALARM: {DEPLOYS_PER_DAY} escrows already today - new \"Accepted\" are rejected")
    if created:
        try:
            await notify_urgent(SessionLocal, "deploy_daily_limit")
        except Exception as e:  # noqa: BLE001 - a message failure must not crash the request
            print(f"[LIMITS] urgent message was not sent: {type(e).__name__}")


async def build_deal(db: AsyncSession, *, created_by: str, creator_id: str, title: str, description: str | None,
                     criteria: list, delivery_fields: list, payout: Decimal, fee: Decimal, work_days: int,
                     attachment: dict | None, customer_id: str | None, executor_id: str | None,
                     addressed: bool = False, service_id: str | None = None, status: str = "created",
                     fee_bps: int | None = None, customer_brief: str | None = None,
                     customer_materials: list | None = None, customer_attachment: dict | None = None) -> Deal:
    """A new deal with a terms fingerprint (not yet added to the session). Shared by "Create deal" and a service order.
    payout - what the executor receives, fee - the fee on top; in the deal amount = deposit (payout + fee)."""
    deposit = payout + fee
    fee_bps = FEE_BPS if fee_bps is None else fee_bps
    # The number, id and creation time are needed BEFORE insertion: they are part of the terms fingerprint
    deal_id = str(uuid.uuid4())
    number = await db.scalar(select(DEAL_NUMBER_SEQ.next_value()))
    created_at = datetime.utcnow()
    meta = ({"name": attachment["name"], "size": attachment["size"], "sha256": attachment["sha256"]}
            if attachment else None)
    terms = canonical_terms(
        deal_id=deal_id, number=number, created_at=created_at, created_by=created_by, creator_id=creator_id,
        attachment=meta, title=title, description=description, acceptance_criteria=criteria, amount=deposit,
        fee_bps=fee_bps, fee_amount=fee, work_days=work_days, delivery_fields=delivery_fields,
        version=TERMS_FORMAT_VERSION, customer_brief=customer_brief, customer_attachment=customer_attachment,
    )
    terms_hash = compute_terms_hash(terms)
    return Deal(
        id=deal_id, number=number, title=title, description=description, acceptance_criteria=list(criteria),
        amount=deposit, fee_bps=fee_bps, fee_amount=fee, work_days=work_days, terms_hash=terms_hash,
        terms_version=TERMS_FORMAT_VERSION, delivery_fields=list(delivery_fields), created_by=created_by,
        customer_id=customer_id, executor_id=executor_id, addressed=addressed, attachment=attachment,
        service_id=service_id, status=status, created_at=created_at, status_changed_at=created_at,
        customer_brief=customer_brief or None, customer_materials=customer_materials or None,
        customer_attachment=customer_attachment,
    )


@app.post("/api/deals", response_model=DealResponse)
async def create_deal(
    payload: DealCreate,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    user = await upsert_user(db, current_user)
    created_by = payload.created_by   # GROW-01: customer - regular deal, executor - "invoice" from the executor

    # LEG-03: the list of prohibited deals is shown on creation; the creator must confirm the deal is not on it
    if not payload.prohibited_ack:
        raise HTTPException(400, "prohibited_ack_required")

    # Ban on links in the terms: content behind a link can be swapped after consent.
    # The screen highlights this immediately, but the server decides (manifest invariant 10).
    if has_link(payload.title) or has_link(payload.description) or any(has_link(c) for c in payload.acceptance_criteria):
        raise HTTPException(400, "links_forbidden")
    # MON-01 (contract v3): payload.amount - what the executor receives, whole USDT only; 1 % fee on top,
    # the customer deposits the amount + fee. In the deal amount is the deposit, fee_amount the exact fee (app/money.py).
    try:
        fee = fee_on_top(payload.amount, FEE_BPS)
    except MoneyError as e:
        raise HTTPException(400, str(e))
    payout = payload.amount
    deposit = payout + fee
    # SEC-03: pilot limits - the executor amount (what the person enters) and the number of open deals
    if problem := amount_problem(payout):
        raise HTTPException(400, problem)
    if await active_deals(db, user.telegram_id) >= MAX_ACTIVE_DEALS:
        raise HTTPException(409, "active_deals_limit")

    # Spec as a file: uploaded beforehand (POST /api/files), here only an own unused upload is attached
    upload = None
    if payload.attachment_id:
        upload = await db.get(Upload, payload.attachment_id, with_for_update=True)
        if (upload is None or upload.owner_id != user.telegram_id or upload.deal_id is not None
                or upload.service_id is not None):
            raise HTTPException(400, "attachment_invalid")
    attachment = ({"name": upload.name, "size": upload.size, "sha256": upload.sha256} if upload else None)

    # Addressed deal: the other party is the owner of the invite link. Their consent immediately gives "Accepted", so
    # the creator's wallet is needed right now (the address goes into the escrow without the creator's involvement).
    addressee = None
    if payload.invite_code:
        addressee = (await db.execute(select(User).where(User.invite_code == payload.invite_code))).scalar_one_or_none()
        if addressee is None:
            raise HTTPException(404, "invite_not_found")
        if addressee.telegram_id == user.telegram_id:
            raise HTTPException(400, "invite_self")
        if REQUIRE_WALLETS and not user.wallet_address:
            raise HTTPException(400, "wallet_required")
        addressee_column = Deal.executor_id if created_by == "customer" else Deal.customer_id
        pending = (await db.execute(select(func.count()).select_from(Deal).where(
            Deal.addressed.is_(True), Deal.status == "created", addressee_column == addressee.telegram_id))).scalar_one()
        if pending >= ADDRESSED_PENDING_LIMIT:
            raise HTTPException(409, "invite_limit")

    new_deal = await build_deal(
        db, created_by=created_by, creator_id=user.telegram_id, title=payload.title,
        description=payload.description, criteria=list(payload.acceptance_criteria),
        delivery_fields=list(payload.delivery_fields), payout=payout, fee=fee, work_days=payload.work_days,
        attachment=({**attachment, "file_id": upload.file_id, "file_unique_id": upload.file_unique_id}
                    if upload else None),
        customer_id=user.telegram_id if created_by == "customer" else (addressee.telegram_id if addressee else None),
        executor_id=user.telegram_id if created_by == "executor" else (addressee.telegram_id if addressee else None),
        addressed=addressee is not None,
    )
    deal_id, number, created_at, terms_hash = new_deal.id, new_deal.number, new_deal.created_at, new_deal.terms_hash
    db.add(new_deal)
    # LEG-03: suspicious words in the title, description, criteria -> incident in Control (the deal is NOT blocked,
    # the creator is shown nothing - a human decides; app/prohibited.py)
    findings = scan_terms(payload.title, payload.description, list(payload.acceptance_criteria))
    words_kind = incident_kind(findings)
    if upload is not None or words_kind:
        await db.flush()                 # the deal must exist before rows referencing it (uploads, incidents)
    if upload is not None:
        upload.deal_id = deal_id
    words_new = False
    if words_kind:
        _, words_new = await raise_incident(db, words_kind, deal_id, {
            "words": findings, "categories": ", ".join(dict.fromkeys(f["category"] for f in findings))})
    # First log entry: the deal creator fixed the terms
    db.add(DealEvent(deal_id=deal_id, actor_id=user.telegram_id, actor_role=created_by,
                     action="create", from_status=None, to_status="created",
                     # rules_version - version of the rules (with the list of prohibited deals) the creator agreed to (LEG-03)
                     details={"terms_hash": terms_hash, "prohibited_ack": True, "rules_version": TERMS_VERSION,
                              **({"addressed_to": addressee.telegram_id} if addressee else {})},
                     created_at=created_at))
    await db.commit()
    if words_kind:
        print(f"[LEG-03] deal {number}: suspicious words ({words_kind}) - {[f['match'] for f in findings]}")
        if words_new and is_urgent(words_kind):
            background.add_task(notify_urgent, SessionLocal, words_kind)
    if addressee is not None:
        background.add_task(notify_user, addressee.telegram_id, deal_id, Msg(
            "deal.offer", name=current_user.get("first_name") or Msg("word.user"), title=payload.title,
            # to an executor addressee - how much they receive, to a customer addressee - how much to deposit
            amount=fmt_amount(payout if created_by == "customer" else deposit)))

    return DealResponse(
        id=deal_id,
        number=format_deal_number(number, created_at),
        title=new_deal.title,
        status=new_deal.status,
        share_link=f"{MINI_APP_LINK}?startapp=deal_{deal_id}",
        terms_hash=terms_hash,
        addressed=addressee is not None,
    )


# IMPORTANT: /my must be declared before /{deal_id}
@app.get("/api/deals/my")
async def get_my_deals(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    telegram_id = str(current_user["id"])

    stmt = (
        select(Deal)
        .where(or_(Deal.customer_id == telegram_id, Deal.executor_id == telegram_id))
        .order_by(Deal.created_at.desc())
    )
    deals = (await db.execute(stmt)).scalars().all()
    # Deals whose deposit is already being delivered - the home screen does not ask to "Deposit" again
    accepted_ids = [d.id for d in deals if d.status == "accepted" and d.customer_id == telegram_id]
    relaying = await deposit_pending_ids(db, accepted_ids)

    return {
        "deals": [
            {
                "id": d.id,
                "number": format_deal_number(d.number, d.created_at),
                "title": d.title,
                "description": d.description,
                "amount": fmt_amount(d.amount),
                "payout_amount": split_deal(d)[1],
                "fee_on_top": d.fee_amount is not None,
                "status": d.status,
                "role": "customer" if d.customer_id == telegram_id else "executor",
                "created_by": creator_role(d),
                "addressed": d.addressed,
                "service_id": d.service_id,   # service-by-link order
                "created_at": iso(d.created_at),
                # From these fields the home screen decides whose turn it is and which deadline to show
                "status_changed_at": iso(d.status_changed_at),
                "deposit_deadline": iso(d.deposit_deadline),
                "work_deadline": iso(d.work_deadline),
                "review_deadline": iso(d.review_deadline),
                "refund_deadline": iso(d.refund_deadline),
                "start_deadline": iso(d.start_deadline) if d.status == "funded" else None,
                "dispute_deadline": iso(d.dispute_deadline),
                "extension_requested": bool(d.extension_request_days),
                "deposit_pending": d.id in relaying,
            }
            for d in deals
        ]
    }


ACTIVITY_LIMIT = 50


@app.get("/api/activity")
async def get_activity(
    before: int | None = None,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Activity feed "what happened in my deals": log events of all deals where I am the customer or the
    executor, newest first, 50 at a time (then before=<id of the last>). Names follow the deal log rules
    (event_dto): declined executors and arbiters without names. is_me - the event was made by me."""
    uid = str(current_user["id"])
    stmt = (
        select(DealEvent, Deal)
        .join(Deal, Deal.id == DealEvent.deal_id)
        .where(or_(Deal.customer_id == uid, Deal.executor_id == uid))
        .order_by(DealEvent.id.desc())
        .limit(ACTIVITY_LIMIT)
    )
    if before:
        stmt = stmt.where(DealEvent.id < before)
    rows = (await db.execute(stmt)).all()
    names = await user_names(db, [x for _, d in rows for x in (d.customer_id, d.executor_id)])
    items = []
    for e, d in rows:
        item = event_dto(e, d, names)
        item["is_me"] = e.actor_id == uid
        item["deal"] = {"id": d.id, "number": format_deal_number(d.number, d.created_at), "title": d.title,
                        "status": d.status, "role": "customer" if d.customer_id == uid else "executor"}
        items.append(item)
    return {"events": items, "has_more": len(rows) == ACTIVITY_LIMIT}


@app.get("/api/deals/{deal_id}")
async def get_deal(
    deal_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(verify_telegram_init_data),
):
    stmt = (
        select(Deal)
        .options(selectinload(Deal.customer), selectinload(Deal.executor))
        .where(Deal.id == deal_id)
    )
    deal = (await db.execute(stmt)).scalar_one_or_none()
    if not deal:
        raise HTTPException(404, "Deal not found")

    uid = str(current_user["id"])
    viewer_is_arbiter = await is_arbiter(db, uid)
    if deal.customer_id == uid:
        role = "customer"
    elif deal.executor_id == uid:
        role = "executor"
    elif viewer_is_arbiter and deal.dispute_opened_at is not None:
        role = "arbiter"   # an arbiter sees a disputed deal in full (also after the decision)
    else:
        role = "visitor"

    # A stranger sees a deal only while it is open; an addressed deal - never (it is for one person)
    if role == "visitor" and (deal.status != "created" or deal.addressed):
        raise HTTPException(403, "deal_addressed" if deal.addressed else "Deal is not available")

    me = await db.get(User, uid)
    service = await db.get(Service, deal.service_id) if deal.service_id else None
    fee_amount, payout_amount = split_deal(deal)
    invitee_user = deal.executor if invitee_role(deal) == "executor" else deal.customer

    # Only participants see the log. A stranger (before responding) sees the terms and the creation date,
    # but not the history: it may contain other executors the customer declined.
    events = []
    rows = []
    if role != "visitor":
        rows = (await db.execute(
            select(DealEvent).where(DealEvent.deal_id == deal.id).order_by(DealEvent.id)
        )).scalars().all()
        names = {u.telegram_id: display_name(u) for u in (deal.customer, deal.executor) if u}
        if role == "arbiter":
            names.update(await user_names(db, [e.actor_id for e in rows if e.actor_role == ROLE_ARBITER]
                                          + [deal.arbiter_id]))
        events = [event_dto(e, deal, names, show_staff_names=role == "arbiter") for e in rows]

    dispute = None
    if deal.dispute_opened_at is not None and role != "visitor":
        arbiter_name = None
        if role == "arbiter" and deal.arbiter_id:
            arbiter_name = (await user_names(db, [deal.arbiter_id])).get(deal.arbiter_id)
        dispute = {
            "opened_at": iso(deal.dispute_opened_at),
            "opened_by": deal.dispute_opened_by,
            "deadline": iso(deal.dispute_deadline),
            "arbiter_assigned": bool(deal.arbiter_id),
            "arbiter_is_me": deal.arbiter_id == uid,
            "arbiter_name": arbiter_name,          # arbiters only
            "statements": statement_usage(rows),   # {customer: {used, limit}, executor: {...}}
            "max_links": 5,
            "max_review_extension_days": DISPUTE_EXTEND_MAX_DAYS,
        }

    return {
        "id": deal.id,
        "number": format_deal_number(deal.number, deal.created_at),
        "created_at": iso(deal.created_at),
        "title": deal.title,
        "description": deal.description,
        "acceptance_criteria": deal.acceptance_criteria or [],
        "delivery_fields": deal.delivery_fields or [],   # delivery form (empty for old deals)
        # Spec as a file: name, size and fingerprint (file_id is not returned - the bot sends the file)
        "attachment": {k: deal.attachment[k] for k in ("name", "size", "sha256")} if deal.attachment else None,
        "work_days": deal.work_days,
        "terms_hash": deal.terms_hash,
        "amount": fmt_amount(deal.amount),
        "fee_bps": deal.fee_bps,
        "fee_amount": fee_amount,
        "payout_amount": payout_amount,       # what the executor receives
        # MON-01: fee on top (the customer pays amount = payout + fee) or from the amount (old deals)
        "fee_on_top": deal.fee_amount is not None,
        "escrow_version": deal.escrow_version or ("0.2.0" if deal.escrow_address else None),
        "status": deal.status,
        "events": events,
        "role": role,
        "created_by": creator_role(deal),
        "addressed": deal.addressed,
        # Service by link: the deal is a service order (the link code - for "Create similar" and going to the service)
        "service": ({"code": service.code, "status": service.status} if service else None),
        # Service order: the client's description (part of the terms) and links to their materials (not terms)
        "customer_brief": deal.customer_brief,
        "customer_materials": deal.customer_materials or [],
        "customer_attachment": attachment_meta(deal.customer_attachment),
        "is_customer": role == "customer",
        "has_wallet": bool(me and me.wallet_address),
        # For the creator before "Accept" - whether the responder has a wallet connected (cannot accept without it)
        "invitee_has_wallet": (bool(invitee_user.wallet_address) if invitee_user else False)
        if role == creator_role(deal) else None,
        # Addresses baked into the escrow on "Accept" (payout to the executor, refund to the customer) - shown to the parties
        "customer_wallet": deal.customer_wallet if role in ("customer", "executor", "arbiter") else None,
        "executor_wallet": deal.executor_wallet if role in ("customer", "executor", "arbiter") else None,
        "escrow_address": deal.escrow_address,
        # OPS-06: escrow emergency deadline (after it the emergency refund page returns the money to the customer without
        # AmberShell) - the later of the value stored in the escrow and the target the worker is still delivering
        "emergency_at": (datetime.utcfromtimestamp(max(deal.emergency_at or 0, deal.emergency_target or 0))
                         .isoformat() + "Z") if (deal.emergency_at or deal.emergency_target)
        and role in ("customer", "executor", "arbiter") else None,
        # Escrow state from the last blockchain read (0 being created, 1 awaiting deposit, 2 funded, 3 released,
        # 4 refunded, 5 cancelled); None - no escrow. The frontend shows the deposit button only at 1.
        "escrow_state": deal.escrow_state,
        # The deposit is signed and being delivered - the deposit button is hidden (customer only)
        "deposit_pending": (deal.id in await deposit_pending_ids(db, [deal.id]))
        if role == "customer" and deal.status == "accepted" else False,
        "chain_mode": CHAIN_MODE,
        "deposit_deadline": iso(deal.deposit_deadline),
        "review_deadline": iso(deal.review_deadline),
        "work_deadline": iso(deal.work_deadline),
        "refund_deadline": iso(deal.refund_deadline),
        "start_deadline": iso(deal.start_deadline) if deal.status == "funded" else None,
        # "Trust and payout review": the payout is held until a staff member confirms (trust.py) - visible to the parties
        "payout_review": deal.status == "releasing" and (await db.execute(select(ChainOperation.id).where(
            ChainOperation.deal_id == deal.id, ChainOperation.kind == OP_RELEASE, ChainOperation.status.in_(OP_ACTIVE),
            func.coalesce(ChainOperation.params["review"].as_string(), "") == "required"))).first() is not None,
        "revision_count": deal.revision_count,
        "max_revisions": MAX_REVISIONS,
        # Executor's extension request awaiting the customer's answer (both participants see it)
        "extension_request": {
            "days": deal.extension_request_days,
            "reason": deal.extension_request_reason,
            "at": iso(deal.extension_requested_at),
        } if deal.extension_request_days and role != "visitor" else None,
        "share_link": f"{MINI_APP_LINK}?startapp=deal_{deal.id}" if role == creator_role(deal) else None,
        "customer": user_dto(deal.customer),
        "executor": user_dto(deal.executor),
        # GROW-05: the parties' deal passports - only for those who chose to show it (short line in the deal header)
        "passports": {"customer": await passport.passport_dto(db, deal.customer),
                      "executor": await passport.passport_dto(db, deal.executor)},
        "dispute": dispute,
        "viewer": {"is_arbiter": viewer_is_arbiter, "is_owner": is_owner(uid)},
    }


# Dev simulation of a deposit without a contract and watcher. Works only with ENV=dev.
@app.post("/api/dev/deals/{deal_id}/fund")
async def dev_fund(
    deal_id: str,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    if ENV != "dev":
        raise HTTPException(404, "Not found")
    if CHAIN_ENABLED:
        # With real escrows "funded" is set only from a blockchain read, otherwise the payout would hit an empty escrow
        raise HTTPException(409, "simulated_deposit_disabled_in_testnet_mode")

    deal = await get_deal_locked(db, deal_id)
    if str(current_user["id"]) != deal.customer_id:
        raise HTTPException(403, "Not allowed for your role")
    if deal.status != "accepted":
        raise HTTPException(409, f"Cannot fund in status '{deal.status}'")

    system_transition(db, deal, "dev_fund", "funded", details={"simulated": True})
    start_work_clock(deal, datetime.utcnow())
    executor_id, title, d_id = deal.executor_id, deal.title, deal.id
    await db.commit()

    background.add_task(notify_user, executor_id, d_id, Msg("dev.funded", title=title))
    return {"success": True, "status": "funded"}


# ---------------------------------------------------------------------------
# Deposit (app/deposit.py)
# ---------------------------------------------------------------------------

DEPOSIT_HIDE_BEFORE = timedelta(minutes=30)   # the deposit button is hidden 30 min before the window ends (payment "in flight")


async def deposit_deal(db: AsyncSession, deal_id: str, user_id: str) -> Deal:
    """The deal this user can deposit into right now (otherwise an HTTP error with a code)."""
    deal = await db.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(404, "Deal not found")
    if str(user_id) != deal.customer_id:
        raise HTTPException(403, "Not allowed for your role")
    if not CHAIN_ENABLED or deal.status != "accepted":
        raise HTTPException(409, "deposit_not_available")
    if deal.escrow_state != STATE_AWAITING_DEPOSIT or not deal.escrow_address or not deal.customer_wallet:
        raise HTTPException(409, "deposit_escrow_not_ready")
    if deal.deposit_deadline and datetime.utcnow() > deal.deposit_deadline - DEPOSIT_HIDE_BEFORE:
        raise HTTPException(409, "deposit_window_closing")
    return deal


async def deposit_payer(db: AsyncSession, deal: Deal, user_id, payer: str | None) -> Address:
    """Which wallet the deposit is paid from.

    The escrow does not care where the USDT comes from - it checks only the real token and the amount; the customer
    wallet in the escrow is the REFUND address, and it does not change. So paying is allowed from the deal wallet or from
    the wallet currently confirmed in the profile (ton_proof): a customer whose deal wallet has no USDT or TON connects
    another one and pays from it, without recreating the escrow. Foreign (unconfirmed) wallets are not accepted - the
    deposit sender must be checked (AML)."""
    deal_wallet = Address(deal.customer_wallet)
    if not payer:
        return deal_wallet
    try:
        chosen = Address(payer)
    except Exception:
        raise HTTPException(400, "deposit_wallet_invalid") from None
    if chosen == deal_wallet:
        return deal_wallet
    user = await db.get(User, str(user_id))
    if user and user.wallet_address:
        try:
            if Address(user.wallet_address) == chosen:
                return chosen
        except Exception:
            pass
    raise HTTPException(409, "deposit_wallet_not_verified")


async def relay_pending(db: AsyncSession, deal_id: str) -> bool:
    """Whether there is an unfinished deposit delivery (relay_deposit operation)."""
    row = (await db.execute(select(ChainOperation.id).where(
        ChainOperation.deal_id == deal_id, ChainOperation.kind == OP_RELAY,
        ChainOperation.status.in_(OP_ACTIVE)))).first()
    return row is not None


DEPOSIT_SENT_PENDING = timedelta(minutes=5)   # the deposit button stays hidden this long after "I sent it myself"


async def deposit_pending_ids(db: AsyncSession, deal_ids: list[str]) -> set[str]:
    """Deals whose deposit is "in flight": the worker is delivering the signature or the customer has just sent the transfer."""
    if not deal_ids:
        return set()
    relaying = set((await db.execute(select(ChainOperation.deal_id).where(
        ChainOperation.deal_id.in_(deal_ids), ChainOperation.kind == OP_RELAY,
        ChainOperation.status.in_(OP_ACTIVE)))).scalars().all())
    sent = set((await db.execute(select(DealEvent.deal_id).where(
        DealEvent.deal_id.in_(deal_ids), DealEvent.action == "deposit_sent",
        DealEvent.created_at > datetime.utcnow() - DEPOSIT_SENT_PENDING))).scalars().all())
    return relaying | sent


async def relay_limits(db: AsyncSession, deal: Deal) -> None:
    """Delivery limits (operator wallet protection, SEC-04): per deal and per customer per day."""
    per_deal = (await db.execute(select(func.count()).select_from(ChainOperation).where(
        ChainOperation.deal_id == deal.id, ChainOperation.kind == OP_RELAY))).scalar_one()
    if per_deal >= RELAYS_PER_DEAL:
        raise HTTPException(409, "deposit_relay_limit")
    since = datetime.utcnow() - timedelta(days=1)
    per_day = (await db.execute(select(func.count()).select_from(ChainOperation).join(
        Deal, Deal.id == ChainOperation.deal_id).where(
        Deal.customer_id == deal.customer_id, ChainOperation.kind == OP_RELAY,
        ChainOperation.created_at > since))).scalar_one()
    if per_day >= RELAYS_PER_CUSTOMER_DAY:
        raise HTTPException(409, "deposit_daily_limit")


async def customer_usdt(client, customer: Address) -> tuple[Address, int]:
    """The customer's USDT wallet and its balance (no wallet yet - 0)."""
    jw = await customer_jetton_wallet(client, platform_addresses()["jetton_minter"], customer)
    return jw, await read_jetton_balance(client, jw)


def wallet_log(info) -> str:
    if info is None:
        return "wallet: no info"
    feats = []
    for f in info.features or []:
        if isinstance(f, dict):
            feats.append(f.get("name", "?") + (f"(max {f['maxMessages']})" if "maxMessages" in f else ""))
        else:
            feats.append(str(f))
    return f"wallet: {info.app_name} {info.app_version} {info.platform}, features: {', '.join(feats) or '-'}"


async def ensure_not_paused(db: AsyncSession) -> None:
    """SEC-02: while payouts are paused, do not enqueue operations that give money away (deposit delivery, TON for gas,
    faucet): they would wait for the pause to lift anyway, and the customer's signature would go stale meanwhile."""
    if (await get_pause(db)).get("on"):
        raise HTTPException(409, "platform_paused")


@app.post("/api/deals/{deal_id}/deposit/request")
async def deposit_request(
    deal_id: str,
    body: DepositRequestBody,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    deal = await deposit_deal(db, deal_id, current_user["id"])
    if body.mode == "sign":
        await ensure_not_paused(db)   # the worker delivers the signature - do not ask for it in vain during a pause
    if await relay_pending(db, deal.id):
        raise HTTPException(409, "deposit_in_progress")
    customer = await deposit_payer(db, deal, current_user["id"], body.payer)   # the wallet that pays
    platform = platform_addresses()
    try:
        async with make_toncenter_client() as client:
            jw, balance = await customer_usdt(client, customer)
            ton = (await client.get_info(customer)).balance if body.mode == "send" else 0
    except DepositError as e:
        raise HTTPException(503, str(e))
    except Exception as e:
        print(f"[DEPOSIT] deal {deal.number}: could not ask the minter: {type(e).__name__}: {e}")
        raise HTTPException(503, "deposit_chain_unavailable")
    print(f"[DEPOSIT] deal {deal.number}: request ({body.mode}) {deal.amount} USDT, on the wallet "
          f"{balance / USDT_UNITS} USDT, {wallet_log(body.wallet)}")
    if balance < to_units(deal.amount):
        # Do not ask for a signature if the transfer would fail anyway (and the delivery gas would be wasted)
        raise HTTPException(409, "deposit_no_funds")
    response, value = platform["operator"], None
    if body.mode == "send":
        # The customer sends the transfer - the wallet needs TON for gas
        if ton < TOPUP_NEED:
            raise HTTPException(409, "deposit_need_gas")
        value = SEND_DEPOSIT_VALUE
        # The transfer change goes to whoever paid the gas: the operator if it sent TON for this deal, otherwise the customer
        if not await topped_up(db, deal.id):
            response = customer
    request = build_deposit_request(
        amount=to_units(deal.amount), escrow=Address(deal.escrow_address), customer=customer,
        customer_jetton_wallet=jw, response=response, network=get_network(), now=int(time.time()),
        **({"value": value} if value else {}),
    )
    # payer_wallet_raw - which wallet signs/sends (the frontend compares it with the one connected in TON Connect);
    # customer_wallet_raw - the deal wallet (refund address in the escrow)
    return {"request": request, "payer_wallet_raw": customer.to_str(is_user_friendly=False),
            "customer_wallet_raw": Address(deal.customer_wallet).to_str(is_user_friendly=False)}


@app.post("/api/deals/{deal_id}/deposit/signed")
async def deposit_signed(
    deal_id: str,
    body: DepositSignedBody,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    deal = await deposit_deal(db, deal_id, current_user["id"])
    await ensure_not_paused(db)
    if await relay_pending(db, deal.id):
        raise HTTPException(409, "deposit_in_progress")
    await relay_limits(db, deal)
    customer = await deposit_payer(db, deal, current_user["id"], body.payer)   # the wallet that signed the transfer
    try:
        sd = inspect_signed(body.internal_boc)
    except DepositError as e:
        print(f"[DEPOSIT] deal {deal.number}: cannot parse the signed message ({e}), {wallet_log(body.wallet)}")
        raise HTTPException(400, str(e))
    try:
        async with make_toncenter_client() as client:
            jw, balance = await customer_usdt(client, customer)
            public_key, meta = await wallet_public_key(client, customer, sd)
    except DepositError as e:
        raise HTTPException(503, str(e))
    except Exception as e:
        print(f"[DEPOSIT] deal {deal.number}: network unavailable: {type(e).__name__}: {e}")
        raise HTTPException(503, "deposit_chain_unavailable")
    summary = sd.summary()
    print(f"[DEPOSIT] deal {deal.number}: signed {summary}, wallet on chain {meta}, {wallet_log(body.wallet)}")
    try:
        check_signed(sd, customer=customer, customer_jetton_wallet=jw, escrow=Address(deal.escrow_address),
                     amount=to_units(deal.amount), public_key=public_key, now=int(time.time()))
    except DepositError as e:
        print(f"[DEPOSIT] deal {deal.number}: check FAILED: {e}")
        raise HTTPException(400, str(e))
    wallet_seqno = meta.get("seqno") if meta.get("state") == "active" else 0
    if wallet_seqno != sd.seqno:
        print(f"[DEPOSIT] deal {deal.number}: wallet seqno {wallet_seqno} != signature seqno {sd.seqno}")
        raise HTTPException(409, "deposit_stale_signature")
    amount = to_units(deal.amount)
    if balance < amount:
        raise HTTPException(409, "deposit_no_funds")

    # The delivery operation goes in the same transaction as the log entry. Under the deal lock:
    # a parallel second request waits and sees that the delivery is already queued.
    db.expire(deal)   # otherwise a repeated select returns the already loaded object without fresh values
    deal = await get_deal_locked(db, deal_id)
    if deal.status != "accepted" or deal.escrow_state != STATE_AWAITING_DEPOSIT:
        raise HTTPException(409, "deposit_not_available")
    op = await enqueue_once(db, deal.id, OP_RELAY, {
        "internal_boc": body.internal_boc,
        "wallet": customer.to_str(is_user_friendly=False),
        "seqno": sd.seqno,
        "amount": amount,
        "expires_at": query_expires(sd.actions[0]["jetton_query_id"]),
    })
    if op is None:
        raise HTTPException(409, "deposit_in_progress")
    db.add(DealEvent(deal_id=deal.id, actor_id=str(current_user["id"]), actor_role="customer", action="deposit_signed",
                     from_status=deal.status, to_status=deal.status, details={"amount": fmt_amount(deal.amount)}))
    await db.commit()
    print(f"[DEPOSIT] deal {deal.number}: check passed, delivery operation enqueued")
    await push_deal_updated(deal.id)
    return {"ok": True, "relayed": True}


# ---------------------------------------------------------------------------
# A wallet without SignMessage sends the transfer itself; TON for gas (gas_topup) - disabled by default
# ---------------------------------------------------------------------------

TOPUPS_PER_DAY_TOTAL = int(os.getenv("DEPOSIT_TOPUP_DAILY_LIMIT", "50"))   # gas_topup cap for the whole platform


def counted_topups():
    """gas_topup operations counted in the limits: TON sent (done/ok), being sent or unknown (failed).
    Skipped and "own TON was enough" (not_needed) are not counted - the operator spent nothing."""
    return (ChainOperation.kind == OP_TOPUP) & (
        ChainOperation.status.in_((*OP_ACTIVE, OP_FAILED))
        | ((ChainOperation.status == OP_DONE) & (ChainOperation.result == "ok")))


async def topped_up(db: AsyncSession, deal_id: str) -> bool:
    row = (await db.execute(select(ChainOperation.id).where(
        ChainOperation.deal_id == deal_id, ChainOperation.kind == OP_TOPUP, ChainOperation.status == OP_DONE,
        ChainOperation.result == "ok"))).first()
    return row is not None


async def topup_limits(db: AsyncSession, deal: Deal) -> None:
    """SEC-04: once per deal, at most TOPUPS_PER_CUSTOMER_DAY per customer and TOPUPS_PER_DAY_TOTAL overall."""
    per_deal = (await db.execute(select(func.count()).select_from(ChainOperation).where(
        ChainOperation.deal_id == deal.id, counted_topups()))).scalar_one()
    if per_deal >= TOPUPS_PER_DEAL:
        raise HTTPException(409, "deposit_topup_used")
    since = datetime.utcnow() - timedelta(days=1)
    per_customer = (await db.execute(select(func.count()).select_from(ChainOperation).join(
        Deal, Deal.id == ChainOperation.deal_id).where(
        Deal.customer_id == deal.customer_id, counted_topups(), ChainOperation.created_at > since))).scalar_one()
    if per_customer >= TOPUPS_PER_CUSTOMER_DAY:
        raise HTTPException(409, "deposit_daily_limit")
    total = (await db.execute(select(func.count()).select_from(ChainOperation).where(
        counted_topups(), ChainOperation.created_at > since))).scalar_one()
    if total >= TOPUPS_PER_DAY_TOTAL:
        print(f"[DEPOSIT] ALARM: daily gas top-up cap ({TOPUPS_PER_DAY_TOTAL}) reached")
        raise HTTPException(409, "deposit_topup_unavailable")


@app.post("/api/deals/{deal_id}/deposit/topup")
async def deposit_topup(
    deal_id: str,
    body: DepositRequestBody,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Prepare gas for a transfer the customer will send. Response: state = ready (enough TON - can
    send) or sending (the operator is sending TON; the frontend repeats the request until it becomes ready)."""
    deal = await deposit_deal(db, deal_id, current_user["id"])
    if not REQUIRE_WALLETS:
        # TON is sent only to a wallet confirmed with ton_proof (with REQUIRE_WALLETS=0 the escrow may hold substitutes)
        raise HTTPException(409, "deposit_topup_unavailable")
    if await relay_pending(db, deal.id):
        raise HTTPException(409, "deposit_in_progress")
    if await has_active(db, deal.id, OP_TOPUP):
        return {"state": "sending"}
    customer = await deposit_payer(db, deal, current_user["id"], body.payer)   # TON and USDT are checked on the payer's wallet
    try:
        async with make_toncenter_client() as client:
            _, usdt = await customer_usdt(client, customer)
            ton = (await client.get_info(customer)).balance
    except DepositError as e:
        raise HTTPException(503, str(e))
    except Exception as e:
        print(f"[DEPOSIT] deal {deal.number}: network unavailable: {type(e).__name__}: {e}")
        raise HTTPException(503, "deposit_chain_unavailable")
    amount = to_units(deal.amount)
    print(f"[DEPOSIT] deal {deal.number}: gas top-up? USDT {usdt / USDT_UNITS}, TON {ton / 1e9}, "
          f"{wallet_log(body.wallet)}")
    if usdt < amount:
        raise HTTPException(409, "deposit_no_funds")
    if ton >= TOPUP_NEED:
        return {"state": "ready"}
    if not DEPOSIT_TOPUP_ENABLED:
        # gas_topup is disabled (SEC-04): the customer pays gas - the frontend shows how much TON is needed on the wallet
        # and suggests a wallet with SignMessage (there AmberShell pays the gas)
        return {"state": "need_gas", "need_ton": f"{TOPUP_NEED / 1e9:f}".rstrip("0").rstrip("."),
                "have_ton": f"{ton / 1e9:.4f}".rstrip("0").rstrip(".")}
    await ensure_not_paused(db)
    await topup_limits(db, deal)

    db.expire(deal)
    deal = await get_deal_locked(db, deal_id)
    if deal.status != "accepted" or deal.escrow_state != STATE_AWAITING_DEPOSIT:
        raise HTTPException(409, "deposit_not_available")
    op = await enqueue_once(db, deal.id, OP_TOPUP, {
        "wallet": customer.to_str(is_user_friendly=False), "value": TOPUP_VALUE, "amount": amount,
    })
    if op is not None:
        await db.commit()
        print(f"[DEPOSIT] deal {deal.number}: gas top-up operation {TOPUP_VALUE / 1e9} TON enqueued")
    return {"state": "sending"}


@app.post("/api/deals/{deal_id}/deposit/sent")
async def deposit_sent(
    deal_id: str,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """The customer sent the transfer from their wallet. This is only a log entry and "deposit in flight" for 5 minutes -
    "Funded" is still set by the watcher after reading the escrow."""
    deal = await deposit_deal(db, deal_id, current_user["id"])
    if deal.id in await deposit_pending_ids(db, [deal.id]):
        return {"ok": True}
    db.add(DealEvent(deal_id=deal.id, actor_id=str(current_user["id"]), actor_role="customer", action="deposit_sent",
                     from_status=deal.status, to_status=deal.status, details={"amount": fmt_amount(deal.amount)}))
    await db.commit()
    await push_deal_updated(deal.id)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Test tUSDT (faucet) - dev environment on testnet only
# ---------------------------------------------------------------------------

FAUCET_AMOUNT = to_units(os.getenv("FAUCET_AMOUNT", "1000"))
FAUCET_EVERY = timedelta(days=1)


def faucet_enabled() -> bool:
    return ENV == "dev" and CHAIN_ENABLED and get_network() == "testnet"


async def faucet_state(db: AsyncSession, user: User | None) -> dict:
    uid = user.telegram_id if user else None
    last = (await db.execute(select(ChainOperation).where(
        ChainOperation.kind == OP_FAUCET, ChainOperation.deal_id.is_(None),
        ChainOperation.params["telegram_id"].as_string() == uid,
        ChainOperation.status != OP_FAILED,               # a failed faucet run does not prevent asking again
    ).order_by(ChainOperation.id.desc()).limit(1))).scalar_one_or_none() if uid else None
    pending = bool(last and last.status in OP_ACTIVE)
    available_at = last.created_at + FAUCET_EVERY if last and last.status == OP_DONE else None
    if available_at and available_at <= datetime.utcnow():
        available_at = None
    return {"amount": fmt_amount(Decimal(FAUCET_AMOUNT) / USDT_UNITS), "pending": pending,
            "available_at": iso(available_at), "wallet": user.wallet_address if user else None}


@app.get("/api/dev/faucet")
async def faucet_get(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    if not faucet_enabled():
        raise HTTPException(404, "Not found")
    return await faucet_state(db, await db.get(User, str(current_user["id"])))


@app.post("/api/dev/faucet")
async def faucet_post(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Enqueue a tUSDT faucet transfer to the bound wallet for the worker: once a day per user."""
    if not faucet_enabled():
        raise HTTPException(404, "Not found")
    uid = str(current_user["id"])
    await upsert_user(db, current_user)
    user = await db.get(User, uid, with_for_update=True)   # parallel presses - one at a time
    if not user.wallet_address:
        raise HTTPException(409, "faucet_no_wallet")
    state = await faucet_state(db, user)
    if state["pending"]:
        raise HTTPException(409, "faucet_pending")
    if state["available_at"]:
        raise HTTPException(409, "faucet_too_soon")
    await ensure_not_paused(db)
    db.add(ChainOperation(deal_id=None, kind=OP_FAUCET, params={
        "telegram_id": uid, "wallet": Address(user.wallet_address).to_str(is_user_friendly=False),
        "amount": FAUCET_AMOUNT,
    }))
    await db.commit()
    print(f"[FAUCET] {uid}: faucet transfer {FAUCET_AMOUNT / USDT_UNITS} tUSDT to {user.wallet_address} enqueued")
    return await faucet_state(db, user)


# "Time machine" (ENV=dev only): fast-forward a deal by N hours - all its deadlines move
# N hours back. To test reminders, auto-approval and the deposit timeout in minutes rather than days.
# The escrow emergency deadline is NOT touched (it is on the blockchain); moving deadlines back does not break the invariant.
@app.post("/api/dev/deals/{deal_id}/shift")
async def dev_shift(
    deal_id: str,
    payload: DevShift,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    if ENV != "dev":
        raise HTTPException(404, "Not found")
    deal = await get_deal_locked(db, deal_id)
    uid = str(current_user["id"])
    if uid not in (deal.customer_id, deal.executor_id) and not (
            deal.dispute_opened_at is not None and await is_arbiter(db, uid)):
        raise HTTPException(403, "Not allowed for your role")
    delta = timedelta(hours=payload.hours)
    for field in ("deposit_deadline", "review_deadline", "work_deadline", "extension_requested_at",
                  "refund_deadline", "dispute_deadline", "start_deadline"):
        value = getattr(deal, field)
        if value is not None:
            setattr(deal, field, value - delta)
    system_event(db, deal, "dev_time_shift", {"hours": payload.hours})
    await db.commit()
    background.add_task(process_timeouts)   # do not wait a minute for the next timeouts round
    background.add_task(push_deal_updated, deal_id)
    return {"success": True}


@app.post("/api/control/incidents/{incident_id}/reject_payout")
async def reject_payout(
    incident_id: int,
    payload: IncidentNote,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Payout review: a dispatcher or the owner REJECTS a held payout and hands the deal to an arbiter.
    The payout is withdrawn, the deal goes into dispute (like a normal dispute: 30 days for the arbiter,
    emergency deadline - no earlier than "now + 60 days"), the parties get "payout stopped, add explanations",
    arbiters get "new dispute". Money does not move without a human decision; an honest executor gets it through
    the arbiter after a false alarm. The staff note stays in the incident (not shown to the parties)."""
    uid = await control_require_dispatcher(db, current_user)
    incident = await control_load_open(db, incident_id)
    if incident.kind != "payout_review":
        raise HTTPException(400, "action_not_allowed")
    if incident.assignee_id != uid:
        raise HTTPException(409, "take_first")
    if not incident.deal_id:
        raise HTTPException(409, "no_escrow")
    deal = await get_deal_locked(db, incident.deal_id)
    if uid in (deal.customer_id, deal.executor_id):
        raise HTTPException(409, "party_conflict")
    details = dict(incident.details or {})
    op = await db.get(ChainOperation, int(details.get("op_id") or 0), with_for_update=True)
    if op is None or op.kind != OP_RELEASE or op.status not in OP_ACTIVE or (op.params or {}).get("review") != "required":
        raise HTTPException(409, "nothing_to_approve")
    if deal.status != "releasing":
        raise HTTPException(409, "deal_not_releasing")
    note = payload.note.strip()
    now = datetime.utcnow()
    op.status, op.result, op.done_at = OP_SKIPPED, "review_rejected", now
    prev = deal.status
    await open_dispute(db, deal, now, "staff")
    deal.status, deal.status_changed_at = "disputed", now
    db.add(DealEvent(deal_id=deal.id, actor_id=None, actor_role="system", action="payout_review_rejected",
                     from_status=prev, to_status="disputed", details={"deadline": iso(deal.dispute_deadline)}))
    details["actions"] = [*details.get("actions", []), {
        "action": "reject_payout", "op_id": op.id, "by": uid, "at": iso(now), "note": note}]
    incident.details = details
    incident.status, incident.resolved_at, incident.resolved_by = "resolved", now, uid
    incident.resolution_note = f"Payout rejected, the deal was handed to an arbiter: {note}"
    customer_id, executor_id, title = deal.customer_id, deal.executor_id, deal.title
    arbiters_text = new_dispute_text(deal)
    await db.commit()
    print(f"[CONTROL] {uid}: payout for deal {deal.number} REJECTED -> dispute ({note})")
    for user_id in (customer_id, executor_id):
        background.add_task(notify_user, user_id, deal.id, Msg("deal.payout_rejected", title=title))
    background.add_task(notify_arbiters_new_dispute, deal.id, arbiters_text)
    background.add_task(push_deal_updated, deal.id)
    return {"success": True}


STAFF_CANCEL_STATUSES = ("created", "requested", "accepted")   # before the deposit: there is no money in the escrow


@app.post("/api/control/incidents/{incident_id}/cancel_deal")
async def staff_cancel_deal(
    incident_id: int,
    payload: IncidentNote,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """LEG-03: a dispatcher or the owner CANCELS a deal with prohibited terms - only before the deposit (no money in the
    escrow; the escrow, if created, is closed with Cancel, as on a deposit timeout: a late deposit returns itself,
    one that overtook the cancel - via the worker's Refund). After the deposit - payout review: the payout is held
    (reason prohibited_words), then "Reject and hand to the arbiter". Rule "stricter - any dispatcher" (like the
    blocklist): cancelling before the deposit gives money to nobody. A staff member cannot cancel a deal they are a party to."""
    uid = await control_require_dispatcher(db, current_user)
    incident = await control_load_open(db, incident_id)
    if incident.kind not in PROHIBITED_KINDS:
        raise HTTPException(400, "action_not_allowed")
    if incident.assignee_id != uid:
        raise HTTPException(409, "take_first")
    deal = await get_deal_locked(db, incident.deal_id)
    if uid in (deal.customer_id, deal.executor_id):
        raise HTTPException(409, "party_conflict")
    if deal.status not in STAFF_CANCEL_STATUSES:
        raise HTTPException(409, "deal_already_funded")
    note = payload.note.strip()
    now = datetime.utcnow()
    details = {"incident_id": incident.id}
    system_transition(db, deal, "staff_cancel", "cancelled", details)
    if CHAIN_ENABLED and deal.escrow_address:
        await enqueue_cancel(db, deal.id)
    inc_details = dict(incident.details or {})
    inc_details["actions"] = [*inc_details.get("actions", []), {
        "action": "cancel_deal", "op_id": 0, "by": uid, "at": iso(now), "note": note}]
    incident.details = inc_details
    incident.status, incident.resolved_at, incident.resolved_by = "resolved", now, uid
    incident.resolution_note = f"Deal cancelled (prohibited terms): {note}"
    parties, title = [deal.customer_id, deal.executor_id], deal.title
    await db.commit()
    print(f"[CONTROL] {uid}: deal {deal.number} CANCELLED (prohibited terms): {note}")
    for user_id in parties:
        if user_id:
            background.add_task(notify_user, user_id, deal.id, Msg("deal.staff_cancelled", title=title))
    background.add_task(push_deal_updated, deal.id)
    return {"success": True}


async def aml_accept_gate(db: AsyncSession, deal: Deal, background: BackgroundTasks) -> None:
    """AML on "Accept" in enforce mode. Checks run in a separate session without a link to the deal (its row is locked
    by this request; a foreign key from another session would wait for the lock). Red: the request is rolled back, the
    result and the incident are written in their own transaction (no lock anymore), "Accept" is rejected. Otherwise the
    result goes into this transaction."""
    deal_id = deal.id
    async with SessionLocal() as s:
        summary = await aml_flow.screen_parties(s, deal, deal_id=None)
        await s.commit()
    if summary["level"] == aml.RED:
        await db.rollback()
        async with SessionLocal() as s:
            locked = await load_deal_locked(s, deal_id)
            urgent = await aml_flow.apply(s, locked, aml_flow.CONTEXT_ACCEPT, {**summary, "rejected": True})
            await s.commit()
        print(f"[AML] deal {deal_id}: \"Accept\" rejected - a party's wallet is red")
        for kind in urgent:   # background tasks do not run on error - notify immediately
            try:
                await notify_urgent(SessionLocal, kind)
            except Exception as e:  # noqa: BLE001 - a message failure must not change the response
                print(f"[AML] urgent message was not sent: {type(e).__name__}")
        raise HTTPException(409, "aml_rejected")
    for kind in await aml_flow.apply(db, deal, aml_flow.CONTEXT_ACCEPT, summary):
        background.add_task(notify_urgent, SessionLocal, kind)


@app.post("/api/deals/{deal_id}/{action}")
async def deal_action(
    deal_id: str,
    action: str,
    background: BackgroundTasks,
    payload: DealActionPayload | None = None,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    rule = TRANSITIONS.get(action)
    if not rule:
        raise HTTPException(404, "Unknown action")

    deal = await get_deal_locked(db, deal_id)   # the row is locked until commit
    uid = str(current_user["id"])
    is_customer = uid == deal.customer_id
    creator, invitee = creator_role(deal), invitee_role(deal)

    # --- determine the role ---
    if action == "request" and deal.addressed:
        # Addressed deal: only the addressee may accept the terms; their consent immediately = "Accepted"
        if uid != invitee_id(deal):
            raise HTTPException(403, "deal_addressed")
        if deal.status == "accepted":
            return {"success": True, "status": deal.status}   # repeated click: idempotent
        actor_role = invitee
    elif action == "request":
        if deal.status == "requested" and invitee_id(deal) == uid:
            return {"success": True, "status": deal.status}   # repeated click: idempotent
        if uid in (deal.customer_id, deal.executor_id):
            raise HTTPException(400, "You cannot request your own deal")
        actor_role = invitee   # invitee: an executor on a customer's deal or a customer on an executor's "invoice"
    else:
        # A deal party always acts as a party - even if they are an arbiter: an arbiter cannot decide their own dispute
        if is_customer:
            actor_role = "customer"
        elif uid == deal.executor_id:
            actor_role = "executor"
        elif rule.role == ROLE_ARBITER and await is_arbiter(db, uid):
            actor_role = ROLE_ARBITER
        else:
            actor_role = None

    needed = {"creator": creator, "invitee": invitee}.get(rule.role, rule.role)
    allowed = actor_role == needed or (needed == "party" and actor_role in ("customer", "executor"))
    if not allowed:
        raise HTTPException(403, "Not allowed for your role")
    if deal.status not in rule.from_statuses:
        raise HTTPException(409, f"Action '{action}' is not allowed in status '{deal.status}'")
    if action in ARBITER_CASE_ACTIONS and deal.arbiter_id != uid:
        raise HTTPException(403, "not_your_case")   # "Take the case" first
    if action == "reject" and not deal.addressed:
        raise HTTPException(409, "not_addressed")   # declining an offer is possible only in an addressed deal
    if action == "cancel_order" and not deal.service_id:
        raise HTTPException(409, "not_service_order")   # only a service order can be withdrawn
    # The addressee accepts the terms: response and "Accept" in one step (the creator chose them by creating the deal via
    # their link)
    addressed_accept = action == "request" and deal.addressed

    now = datetime.utcnow()
    details: dict = {}
    text_values: dict = {}   # extra values for the bot message text (days, new deadline, reason)
    forced_status = None     # status change for an action without its own to_status (extend during "Refund")
    extra_messages: list[tuple[str, Msg]] = []   # (recipient, message) - messages beyond rule.notify
    if actor_role in SIDE_NAMES:
        text_values["side"] = Msg(f"side.{actor_role}")
    previous_arbiter = deal.arbiter_id

    # --- explicit consent to the terms ---
    # The executor when responding and the customer when accepting send the fingerprint of the terms they were shown.
    # Match - consent is recorded in the log with exactly this version of the terms.
    if action in TERMS_CONSENT_ACTIONS:
        sent_hash = (payload.terms_hash if payload else None) or ""
        if not sent_hash:
            raise HTTPException(400, "terms_consent_required")
        if sent_hash != deal.terms_hash:
            raise HTTPException(409, "terms_mismatch")
        details["terms_hash"] = deal.terms_hash

    # --- checks and side effects of specific actions ---
    if action == "request":
        me = await upsert_user(db, current_user)
        if REQUIRE_WALLETS and not me.wallet_address:
            raise HTTPException(400, "wallet_required")
        if await active_deals(db, uid) >= MAX_ACTIVE_DEALS + (1 if deal.addressed else 0):
            raise HTTPException(409, "active_deals_limit")   # an addressed deal is already counted for the addressee
        set_invitee(deal, uid)

    # recipients are determined BEFORE executor_id may be cleared
    other_side = deal.executor_id if actor_role == "customer" else deal.customer_id
    recipients = {
        "customer": [deal.customer_id],
        "executor": [deal.executor_id],
        "other": [other_side],
        "parties": [deal.customer_id, deal.executor_id],
        "none": [],
        "creator": [deal.customer_id if creator == "customer" else deal.executor_id],
        "invitee": [invitee_id(deal)],
    }[rule.notify]

    if action == "accept" or addressed_accept:
        # SEC-04: every escrow costs the platform gas - do not let unpaid "Accepted" deals pile up
        if problem := await customer_accept_problem(db, deal.customer_id, now):
            raise HTTPException(409, problem)
        if CHAIN_ENABLED and await deploys_today(db, now) >= DEPLOYS_PER_DAY:
            await alarm_deploy_limit()
            raise HTTPException(409, "deploy_daily_limit")
        customer, executor = deal.customer, deal.executor
        if REQUIRE_WALLETS:
            if not customer or not customer.wallet_address:
                raise HTTPException(400, "customer_wallet_required")
            if not executor or not executor.wallet_address:
                raise HTTPException(400, "executor_wallet_required")
        # Address snapshot: exactly these go into the contract
        deal.customer_wallet = customer.wallet_address if customer else None
        deal.executor_wallet = executor.wallet_address if executor else None
        deal.deposit_deadline = now + DEPOSIT_TTL
        if CHAIN_ENABLED:
            # Only if wallets are not required (REQUIRE_WALLETS=0, dev without TON Connect): test testnet addresses.
            # With REQUIRE_WALLETS=1 only the parties' wallets confirmed with ton_proof go into the escrow.
            if ENV == "dev" and not REQUIRE_WALLETS:
                deal.customer_wallet = deal.customer_wallet or dev_wallet_fallback("customer")
                deal.executor_wallet = deal.executor_wallet or dev_wallet_fallback("executor")
            # SEC-15: in enforce - both parties' wallets are checked BEFORE creating the escrow (in monitor the watcher checks
            # after "Accept", with no delay for people). Red -> refusal: no money yet, no gas spent.
            if aml.enforced():
                await aml_accept_gate(db, deal, background)
            try:
                # The escrow address is known immediately (no key needed); the deploy is a worker operation in this same transaction
                details["escrow_address"] = prepare_escrow(deal)
            except DealEscrowError as e:
                raise HTTPException(400, str(e))
            enqueue(db, deal.id, OP_DEPLOY)

    if action == "cancel" and CHAIN_ENABLED and deal.escrow_address:
        # The escrow already exists or is on its way (the deal was accepted): close it too
        details["escrow"] = await enqueue_cancel(db, deal.id)

    if action == "decline" and deal.service_id:
        # Service order: a declined order is closed, the client stays a party (sees that the order was declined).
        # The deal cannot return to "Created": a stranger could respond to it via the deal link.
        forced_status = "cancelled"
    elif action == "decline":
        details["declined_user_id"] = invitee_id(deal)   # internal audit only, not returned to the frontend
        set_invitee(deal, None)

    if action == "submit":
        # Delivery by form: required "what was done" text + all fields of the customer's form in order
        # + optional own links. Everything goes to the log (immutable) - this is the main material for the arbiter.
        work = payload.work if payload else None
        if work is None:
            raise HTTPException(400, "work_required")
        labels = deal.delivery_fields or []
        if len(work.fields) != len(labels):
            raise HTTPException(400, "delivery_fields_mismatch")
        details["work"] = {
            "text": work.text,
            "fields": [{"label": label, "value": value} for label, value in zip(labels, work.fields)],
            "extra_links": [{"label": x.label, "value": x.value} for x in work.extra_links],
        }
        deal.review_deadline = now + REVIEW_TTL
        deal.review_reminded = False
        _clear_extension_request(deal)   # the work is submitted - the extension request is no longer needed
        deal.refund_deadline = None      # if this answers "Refund" - the request is dropped
        if CHAIN_ENABLED and deal.escrow_address:
            # Emergency deadline invariant: >= end of review + 30 days (otherwise a late submission would let the customer
            # take the money back "by emergency" before auto-approval)
            await ensure_emergency(db, deal, deal.review_deadline)

    # --- work deadline extension ---
    if action == "extend":
        days = payload.days if payload else None
        if not days:
            raise HTTPException(400, "days_required")
        new_deadline = extend_work_deadline(deal, days, now)
        details.update(days=days, deadline=iso(new_deadline))
        text_values.update(days=days, deadline=human_dt(new_deadline))
        if CHAIN_ENABLED and deal.escrow_address:
            await ensure_emergency(db, deal, new_deadline)
        if deal.status == "refund_requested":
            # The customer changed their mind about the refund and gave more time: the request is dropped
            forced_status = "in_progress"
            deal.refund_deadline = None

    if action == "request_extension":
        if deal.extension_request_days:
            raise HTTPException(409, "extension_request_pending")   # one request at a time
        days = payload.days if payload else None
        reason = (payload.reason or "").strip() if payload else ""
        if not days:
            raise HTTPException(400, "days_required")
        if not reason:
            raise HTTPException(400, "reason_required")
        deal.extension_request_days = days
        deal.extension_request_reason = reason
        deal.extension_requested_at = now
        details.update(days=days, reason=reason)
        text_values.update(days=days, reason=reason)

    if action in ("approve_extension", "decline_extension"):
        days = deal.extension_request_days
        if not days:
            raise HTTPException(409, "no_extension_request")
        details["days"] = days
        if action == "approve_extension":
            new_deadline = extend_work_deadline(deal, days, now)
            details["deadline"] = iso(new_deadline)
            text_values.update(days=days, deadline=human_dt(new_deadline))
            if CHAIN_ENABLED and deal.escrow_address:
                await ensure_emergency(db, deal, new_deadline)
        elif payload and payload.reason:
            details["reason"] = payload.reason.strip()
        _clear_extension_request(deal)

    # --- revision, withdrawal, "Refund" ---
    if action == "revision":
        if deal.revision_count >= MAX_REVISIONS:
            raise HTTPException(409, "revision_limit")   # from here only "Accept" or "Dispute"
        reason = (payload.reason or "").strip() if payload else ""
        days = payload.days if payload else None
        if not reason:
            raise HTTPException(400, "reason_required")
        if not days or days > REVISION_MAX_DAYS:
            raise HTTPException(400, "revision_days_invalid")
        deal.revision_count += 1
        # The new deadline is the later of "the old deadline" and "now + revision days": otherwise after
        # returning overdue work the executor would be "overdue" right away and the customer could immediately request a refund.
        new_deadline = max(deal.work_deadline or now, now + timedelta(days=days))
        deal.work_deadline = new_deadline
        deal.work_reminder_stage = reminder_stage(new_deadline, now)
        deal.review_deadline = None
        details.update(reason=reason, days=days, deadline=iso(new_deadline), revision=deal.revision_count)
        text_values.update(reason=reason, deadline=human_dt(new_deadline), revision=deal.revision_count,
                           max_revisions=MAX_REVISIONS)
        if CHAIN_ENABLED and deal.escrow_address:
            await ensure_emergency(db, deal, new_deadline)

    if action == "refund_not_started" and (not deal.start_deadline or deal.start_deadline > now):
        raise HTTPException(409, "start_deadline_not_passed")   # the executor still has time to press "Start"

    if action == "request_refund":
        if not deal.work_deadline or deal.work_deadline > now:
            raise HTTPException(409, "deadline_not_passed")   # a refund may be requested only after the deadline
        deal.refund_deadline = now + REFUND_RESPONSE_TTL
        deal.refund_reminded = False
        _clear_extension_request(deal)   # an extension request the customer did not answer is no longer relevant
        details["deadline"] = iso(deal.refund_deadline)
        text_values["deadline"] = human_dt(deal.refund_deadline)
        if CHAIN_ENABLED and deal.escrow_address:
            await ensure_emergency(db, deal, deal.refund_deadline)

    if action in ("object", "dispute"):
        reason = (payload.reason or "").strip() if payload else ""
        if not reason:
            raise HTTPException(400, "reason_required")
        details["reason"] = reason
        text_values["reason"] = reason
        await open_dispute(db, deal, now, actor_role)
        details["deadline"] = iso(deal.dispute_deadline)

    # --- dispute ---
    if action == "statement":
        text = (payload.text or "").strip() if payload else ""
        if not text:
            raise HTTPException(400, "text_required")
        rows = (await db.execute(
            select(DealEvent).where(DealEvent.deal_id == deal.id,
                                    DealEvent.action.in_(("statement", "ask_question")))
        )).scalars().all()
        usage = statement_usage(rows)[actor_role]
        if usage["used"] >= usage["limit"]:
            raise HTTPException(409, "statement_limit")
        details["text"] = text
        details["links"] = [{"label": x.label, "value": x.value} for x in payload.links]
        if deal.arbiter_id:
            extra_messages.append((deal.arbiter_id, Msg("arb.statement", side=Msg(f"side.{actor_role}"),
                                                        title=deal.title)))

    if action == "take_case":
        if deal.arbiter_id == uid:
            return {"success": True, "status": deal.status}   # repeated click: idempotent
        if deal.arbiter_id and not is_owner(uid):
            raise HTTPException(409, "case_taken")   # only the owner may take over someone else's case
        deal.arbiter_id = uid
        text_values["deadline"] = human_dt(deal.dispute_deadline)
        if previous_arbiter:
            extra_messages.append((previous_arbiter, Msg("arb.taken_over", title=deal.title)))

    if action == "assign_case":
        if not is_owner(uid):
            raise HTTPException(403, "owner_only")
        target = (payload.arbiter_id or "").strip() if payload else ""
        if not target or target not in await arbiter_ids(db):
            raise HTTPException(400, "not_an_arbiter")
        if target in (deal.customer_id, deal.executor_id):
            raise HTTPException(400, "arbiter_is_party")
        deal.arbiter_id = target
        details["arbiter_id"] = target   # internal audit only (not in PUBLIC_EVENT_DETAILS)
        if target != uid:
            extra_messages.append((target, Msg("arb.assigned", title=deal.title,
                                               number=format_deal_number(deal.number, deal.created_at),
                                               deadline=human_dt(deal.dispute_deadline))))
        if previous_arbiter and previous_arbiter not in (target, uid):
            extra_messages.append((previous_arbiter, Msg("arb.reassigned", title=deal.title)))

    if action == "ask_question":
        text = (payload.text or "").strip() if payload else ""
        addressee = payload.addressee if payload else None
        if not text:
            raise HTTPException(400, "text_required")
        if not addressee:
            raise HTTPException(400, "addressee_required")
        details.update(text=text, addressee=addressee)
        targets = {"customer": [deal.customer_id], "executor": [deal.executor_id],
                   "both": [deal.customer_id, deal.executor_id]}[addressee]
        for target in targets:
            extra_messages.append((target, Msg("arb.question", title=deal.title, text=text)))

    if action == "extend_review":
        days = payload.days if payload else None
        if not days or days > DISPUTE_EXTEND_MAX_DAYS:
            raise HTTPException(400, "review_days_invalid")
        base = max(deal.dispute_deadline or now, now)
        deal.dispute_deadline = base + timedelta(days=days)
        deal.dispute_reminder_stage = dispute_stage(deal.dispute_deadline, now)
        details.update(days=days, deadline=iso(deal.dispute_deadline))
        text_values.update(days=days, deadline=human_dt(deal.dispute_deadline))
        if CHAIN_ENABLED and deal.escrow_address:
            await ensure_emergency(db, deal, deal.dispute_deadline)

    if action in ("resolve_release", "resolve_refund"):
        reason = (payload.reason or "").strip() if payload else ""
        if not reason:
            raise HTTPException(400, "reason_required")   # the justification is required, both parties see it
        details["reason"] = reason
        text_values["reason"] = reason
        if CHAIN_ENABLED:
            enqueue(db, deal.id, OP_RELEASE if action == "resolve_release" else OP_REFUND)

    if action in REFUND_ACTIONS:
        if payload and payload.reason:
            details["reason"] = payload.reason.strip()   # the withdrawal reason is optional
        _clear_extension_request(deal)
        deal.refund_deadline = None
        if CHAIN_ENABLED:
            enqueue(db, deal.id, OP_REFUND)

    if action == "approve" and CHAIN_ENABLED:
        enqueue(db, deal.id, OP_RELEASE)

    new_dispute = action in ("dispute", "object")

    # --- the transition itself + log ---
    prev = deal.status
    to_status = "accepted" if addressed_accept else (forced_status or rule.to_status)
    if addressed_accept:
        details["addressed"] = True
    if to_status:   # None - an action without a status change (extension etc.)
        deal.status = to_status
        deal.status_changed_at = now
    db.add(DealEvent(deal_id=deal.id, actor_id=uid, actor_role=actor_role, action=action,
                     from_status=prev, to_status=deal.status, details=details or None))

    fee_amount, payout_amount = split_deal(deal)
    text_key = rule.text
    if creator == "executor" and action in CREATOR_TEXT_ACTIONS:
        text_key = f"{rule.text}_x"   # "The executor confirmed you..." instead of "The customer accepted you..."
    if addressed_accept:
        # To the creator: "... accepted the terms" - to the customer "make the deposit", to the executor "waiting for the deposit"
        text_key = "deal.offer_accepted" if creator == "customer" else "deal.offer_accepted_x"
    if deal.service_id and action == "decline":
        text_key = "deal.decline_order"   # "The executor declined your order..."
    text = Msg(
        text_key,
        title=deal.title,
        name=current_user.get("first_name") or Msg("word.user"),
        amount=fmt_amount(deal.amount),
        payout=payout_amount,
        ttl_hours=int(DEPOSIT_TTL.total_seconds() // 3600),
        **text_values,
    ) if rule.text else None
    new_status = deal.status
    watchers = [deal.customer_id, deal.executor_id, deal.arbiter_id, previous_arbiter]
    arbiters_text = new_dispute_text(deal) if new_dispute else None
    await db.commit()

    if text:
        for user_id in recipients:
            if user_id:
                background.add_task(notify_user, user_id, deal_id, text)
    for user_id, message in extra_messages:
        if user_id:
            background.add_task(notify_user, user_id, deal_id, message)
    if arbiters_text:
        background.add_task(notify_arbiters_new_dispute, deal_id, arbiters_text)
    background.add_task(ws_ping, watchers, deal_id)   # screens of everyone viewing the deal (and the arbiter)
    if action in PAYOUT_RELEASE_ACTIONS and not CHAIN_ENABLED:
        background.add_task(start_payout, deal_id, "release")
    if action in PAYOUT_REFUND_ACTIONS and not CHAIN_ENABLED:
        background.add_task(start_payout, deal_id, "refund")
    return {"success": True, "status": new_status}


# ---------------------------------------------------------------------------
# Profile, arbitration, staff
# ---------------------------------------------------------------------------

@app.get("/api/me")
async def get_me(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Who am I: Telegram ID (a new arbiter sends it to the owner) and my roles.
    Also registers the user in the database: only someone who has opened AmberShell at least once can be made an arbiter."""
    user = await upsert_user(db, current_user)
    await db.commit()
    uid = user.telegram_id
    roles = await roles_of(db, uid)
    return {
        "telegram_id": uid,
        "first_name": user.first_name,
        "username": user.username,
        "photo_url": user.photo_url,
        "is_arbiter": ROLE_ARBITER in roles,
        "is_dispatcher": ROLE_DISPATCHER in roles,
        "is_deputy": ROLE_DEPUTY in roles,
        "is_analyst": ROLE_ANALYST in roles,
        "is_owner": is_owner(uid),
        "roles": roles,
        # Badge on the Control icon: how many open problems (dispatchers only)
        "open_incidents": (await db.execute(select(func.count()).select_from(Incident)
                                            .where(Incident.status == STATUS_OPEN))).scalar_one()
        if ROLE_DISPATCHER in roles else 0,
        # "Arbitration" tile on the home screen: disputes nobody has taken yet (arbiters only)
        "unassigned_disputes": (await db.execute(select(func.count()).select_from(Deal).where(
            Deal.status == "disputed", Deal.arbiter_id.is_(None)))).scalar_one()
        if ROLE_ARBITER in roles else 0,
        # Service rules: whether the current version is accepted (otherwise the frontend shows the rules window)
        "terms_version": TERMS_VERSION,
        "terms_accepted": user.terms_version == TERMS_VERSION,
        # Bot message language: the choice in Profile ('en'/'ru') or 'system' (as in Telegram)
        "language": user.language or "system",
        # Spec as a file: whether PDFs can be attached (the environment has a service channel) and the size limit
        "files_enabled": files_enabled(),
        "max_file_mb": MAX_PDF_BYTES // (1024 * 1024),
        # SEC-03: amount limits and the number of open deals - the create form shows them in advance
        "limits": public_limits(),
    }


# ---------------------------------------------------------------------------
# Spec as a file: Telegram stores the PDF, the server keeps only file_id and the fingerprint (app/files.py)
# ---------------------------------------------------------------------------

UPLOADS_PER_DAY = 30   # uploads per person per day (protects the channel and the bot from junk)


@app.post("/api/files")
async def upload_file(
    file: UploadFile = File(...),
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Upload a PDF before creating the deal: the server checks the format and size, computes SHA-256, the bot puts the file
    into the service channel. Response - {id, name, size, sha256}; the id is passed to POST /api/deals (attachment_id)."""
    if not files_enabled():
        raise HTTPException(503, "files_disabled")
    user = await upsert_user(db, current_user)
    since = datetime.utcnow() - timedelta(days=1)
    today = (await db.execute(select(func.count()).select_from(Upload).where(
        Upload.owner_id == user.telegram_id, Upload.created_at > since))).scalar_one()
    if today >= UPLOADS_PER_DAY:
        raise HTTPException(429, "file_daily_limit")
    data = await file.read(MAX_PDF_BYTES + 1)      # no more than the limit + 1 byte: more - refuse without reading further
    try:
        sha256 = check_pdf(data)
        name = clean_name(file.filename)
        upload_id = str(uuid.uuid4())
        stored = await store_in_channel(data, name, f"upload {upload_id}")
    except FileError as e:
        raise HTTPException(400 if str(e).startswith("file_") and str(e) != "file_store_failed" else 503, str(e))
    db.add(Upload(id=upload_id, owner_id=user.telegram_id, name=name, size=len(data), sha256=sha256,
                  file_id=stored["file_id"], file_unique_id=stored["file_unique_id"]))
    await db.commit()
    print(f"[FILES] {user.telegram_id}: uploaded \"{name}\" ({len(data)} bytes, sha256 {sha256[:12]}...)")
    return {"id": upload_id, "name": name, "size": len(data), "sha256": sha256}


@app.post("/api/deals/{deal_id}/attachment/send")
async def send_attachment(
    deal_id: str,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Send the deal's spec file to the private chat with the bot. To whoever sees the deal: the parties, the dispute
    arbiter, a stranger - while the deal is open for responses (they read the terms before responding)."""
    deal = await db.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(404, "Deal not found")
    uid = str(current_user["id"])
    party = uid in (deal.customer_id, deal.executor_id)
    arbiter = deal.dispute_opened_at is not None and await is_arbiter(db, uid)
    visitor_ok = deal.status == "created" and not deal.addressed
    if not (party or arbiter or visitor_ok):
        raise HTTPException(403, "Deal is not available")
    if not deal.attachment:
        raise HTTPException(404, "no_attachment")
    user = await upsert_user(db, current_user)
    await db.commit()
    caption = render(Msg("file.caption_order_about" if deal.service_id else "file.caption", title=deal.title,
                         number=format_deal_number(deal.number, deal.created_at),
                         sha256=deal.attachment["sha256"]), lang_for(user.language, user.language_code))
    try:
        await send_to_chat(uid, deal.attachment["file_id"], caption)
    except FileError as e:
        raise HTTPException(409 if str(e) == "bot_not_started" else 503, str(e))
    return {"ok": True}


# ---------------------------------------------------------------------------
# Service by link (app/services.py)
# ---------------------------------------------------------------------------

def attachment_meta(a: dict | None) -> dict | None:
    return {"name": a["name"], "size": a["size"], "sha256": a["sha256"]} if a else None


def service_money(service: Service) -> tuple[Decimal, Decimal]:
    """(fee, deposit) of one order: the executor amount is whole, the fee is on top (MON-01)."""
    fee = fee_on_top(service.payout_amount, service.fee_bps)
    return fee, service.payout_amount + fee


def service_dto(service: Service, owner: User | None, counts: dict | None = None) -> dict:
    fee, deposit = service_money(service)
    return {
        "id": service.id,
        "code": service.code,
        "link": service_link(service.code),
        "title": service.title,
        "description": service.description,
        "acceptance_criteria": service.acceptance_criteria or [],
        "delivery_fields": service.delivery_fields or [],
        "payout_amount": fmt_amount(service.payout_amount),
        "fee_amount": fmt_amount(fee),
        "amount": fmt_amount(deposit),
        "fee_bps": service.fee_bps,
        "work_days": service.work_days,
        "attachment": attachment_meta(service.attachment),
        "capacity": service.capacity,
        "status": service.status,
        "terms_hash": service.terms_hash,
        "created_at": iso(service.created_at),
        "owner": user_dto(owner),
        **({"counts": counts} if counts is not None else {}),
    }


@app.post("/api/services")
async def create_service(
    payload: ServiceCreate,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """The executor describes the service once and gets a link for a channel/profile."""
    user = await upsert_user(db, current_user)
    if not payload.prohibited_ack:
        raise HTTPException(400, "prohibited_ack_required")
    if has_link(payload.title) or has_link(payload.description):
        raise HTTPException(400, "links_forbidden")
    try:
        fee_on_top(payload.amount, FEE_BPS)
    except MoneyError as e:
        raise HTTPException(400, str(e))
    if problem := amount_problem(payload.amount):
        raise HTTPException(400, problem)
    # Orders are confirmed by the executor, "Accept" needs their wallet - without it orders would get stuck
    if REQUIRE_WALLETS and not user.wallet_address:
        raise HTTPException(400, "wallet_required")
    if await open_services(db, user.telegram_id) >= MAX_OPEN_SERVICES:
        raise HTTPException(409, "service_limit")
    upload = None
    if payload.attachment_id:
        upload = await db.get(Upload, payload.attachment_id, with_for_update=True)
        if (upload is None or upload.owner_id != user.telegram_id or upload.deal_id is not None
                or upload.service_id is not None):
            raise HTTPException(400, "attachment_invalid")
    attachment = ({"name": upload.name, "size": upload.size, "sha256": upload.sha256, "file_id": upload.file_id,
                   "file_unique_id": upload.file_unique_id} if upload else None)
    now = datetime.utcnow()
    service = Service(
        code=await new_service_code(db), owner_id=user.telegram_id, title=payload.title,
        description=payload.description, acceptance_criteria=[],   # the criteria are written by the client when ordering
        delivery_fields=list(payload.delivery_fields), payout_amount=payload.amount, fee_bps=FEE_BPS,
        work_days=payload.work_days, attachment=attachment, capacity=payload.capacity, status=STATUS_ACTIVE,
        terms_hash=service_hash(user.telegram_id, payload.title, payload.description,
                                [], list(payload.delivery_fields),
                                to_units(payload.amount), FEE_BPS, payload.work_days, attachment),
        rules_version=TERMS_VERSION, created_at=now, status_changed_at=now,
    )
    db.add(service)
    if upload is not None:
        await db.flush()
        upload.service_id = service.id
    await db.commit()
    print(f"[SERVICE] {user.telegram_id} created service {service.code} \"{service.title}\"")
    return {"id": service.id, "code": service.code, "link": service_link(service.code),
            "terms_hash": service.terms_hash}


@app.get("/api/services/my")
async def my_services(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    uid = str(current_user["id"])
    rows = (await db.execute(select(Service).where(Service.owner_id == uid)
                             .order_by(Service.created_at.desc()))).scalars().all()
    counts = await order_counts(db, [x.id for x in rows])
    owner = await db.get(User, uid)
    return {"services": [service_dto(x, owner, counts[x.id]) for x in rows],
            "limits": {"open": sum(1 for x in rows if x.status in OPEN_SERVICE_STATUSES),
                       "max_open": MAX_OPEN_SERVICES}}


async def _service_by_code(db: AsyncSession, code: str, lock: bool = False) -> Service:
    q = select(Service).where(Service.code == code)
    if lock:
        q = q.with_for_update()
    service = (await db.execute(q)).scalar_one_or_none()
    if service is None:
        raise HTTPException(404, "service_not_found")
    return service


async def _client_pending(db: AsyncSession, uid: str, service_id: str) -> tuple[int, str | None]:
    """How many of the client's orders across all services await confirmation and the id of the pending order for THIS service."""
    rows = (await db.execute(select(Deal.id, Deal.service_id).where(
        Deal.service_id.is_not(None), Deal.customer_id == uid, Deal.status == "requested"))).all()
    here = next((deal_id for deal_id, sid in rows if sid == service_id), None)
    return len(rows), here


@app.get("/api/services/{code}")
async def get_service(
    code: str,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Service card by link - visible to anyone with the link (a public storefront)."""
    user = await upsert_user(db, current_user)
    await db.commit()
    service = await _service_by_code(db, code)
    uid = user.telegram_id
    is_mine = service.owner_id == uid
    counts = (await order_counts(db, [service.id]))[service.id]
    pending_total, pending_here = await _client_pending(db, uid, service.id)
    problem = None if is_mine else order_problem(service, uid, counts, pending_total, int(bool(pending_here)))
    return {
        **service_dto(service, await db.get(User, service.owner_id), counts if is_mine else None),
        "is_owner": is_mine,
        "busy": bool(service.capacity and counts["busy"] >= service.capacity),
        "order_problem": problem,          # why ordering is not possible (None - it is)
        "outdated": bool(service.acceptance_criteria),   # old service (criteria written by the executor)
        "my_pending_deal_id": pending_here,
        "has_wallet": bool(user.wallet_address),
        "chain_mode": CHAIN_MODE,   # the order sheet shows the wallet balance only on chain
    }


@app.post("/api/services/{code}/order")
async def order_service(
    code: str,
    payload: ServiceOrderBody,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """The client orders the service: their deal (a copy of the terms) is created straight in "Responded" -
    the executor confirms or declines it like a response to an "invoice" (GROW-01)."""
    service = await _service_by_code(db, code, lock=True)   # lock: queue limits and "busy" without races
    client = await upsert_user(db, current_user)
    uid = client.telegram_id
    if payload.terms_hash != service.terms_hash:
        raise HTTPException(409, "terms_mismatch")
    # The order description is part of the terms - links are banned in it, as in a deal description; materials go in a separate list
    if not payload.brief:   # required: without a description the executor cannot assess the order
        raise HTTPException(400, "brief_required")
    if has_link(payload.brief):
        raise HTTPException(400, "links_forbidden_brief")
    criteria = list(payload.criteria)   # the acceptance criteria are written by the client - part of the deal terms
    if not criteria:
        raise HTTPException(400, "criteria_required")
    if any(has_link(c) for c in criteria):
        raise HTTPException(400, "links_forbidden_criteria")
    materials = [{"label": m.label, "value": m.value} for m in payload.materials]
    upload = None
    if payload.attachment_id:   # Client's spec: own unused upload (POST /api/files)
        upload = await db.get(Upload, payload.attachment_id, with_for_update=True)
        if (upload is None or upload.owner_id != uid or upload.deal_id is not None
                or upload.service_id is not None):
            raise HTTPException(400, "attachment_invalid")
    counts = (await order_counts(db, [service.id]))[service.id]
    pending_total, pending_here = await _client_pending(db, uid, service.id)
    if problem := order_problem(service, uid, counts, pending_total, int(bool(pending_here))):
        raise HTTPException(409, problem)
    if REQUIRE_WALLETS and not client.wallet_address:
        raise HTTPException(400, "wallet_required")
    if problem := amount_problem(service.payout_amount):   # pilot limits may have changed since the service was created
        raise HTTPException(409, problem)
    if await active_deals(db, uid) >= MAX_ACTIVE_DEALS:
        raise HTTPException(409, "active_deals_limit")
    if await active_deals(db, service.owner_id) >= MAX_ACTIVE_DEALS:
        raise HTTPException(409, "service_busy")       # the executor has an open-deals limit (SEC-03)

    fee, _ = service_money(service)
    deal = await build_deal(
        db, created_by="executor", creator_id=service.owner_id, title=service.title,
        description=service.description, criteria=criteria,
        delivery_fields=list(service.delivery_fields or []), payout=service.payout_amount, fee=fee,
        work_days=service.work_days, attachment=service.attachment, customer_id=uid,
        executor_id=service.owner_id, service_id=service.id, status="requested", fee_bps=service.fee_bps,
        customer_brief=payload.brief, customer_materials=materials,
        customer_attachment=({"name": upload.name, "size": upload.size, "sha256": upload.sha256,
                              "file_id": upload.file_id, "file_unique_id": upload.file_unique_id} if upload else None),
    )
    db.add(deal)
    await db.flush()
    if upload is not None:
        upload.deal_id = deal.id
    # Log: the service terms were composed by the executor, the order description, criteria and spec - by the client when ordering
    db.add(DealEvent(deal_id=deal.id, actor_id=service.owner_id, actor_role="executor", action="create",
                     from_status=None, to_status="created",
                     details={"terms_hash": deal.terms_hash, "service_id": service.id,
                              "service_terms_hash": service.terms_hash, "prohibited_ack": True,
                              "rules_version": service.rules_version},
                     created_at=deal.created_at))
    db.add(DealEvent(deal_id=deal.id, actor_id=uid, actor_role="customer", action="request",
                     from_status="created", to_status="requested",
                     details={"terms_hash": deal.terms_hash, "service_terms_hash": service.terms_hash,
                              "service": True, "materials": materials, "criteria_by": "customer"},
                     created_at=deal.created_at))
    findings = scan_terms(service.title, service.description, criteria, payload.brief)
    words_kind = incident_kind(findings)
    words_new = False
    if words_kind:
        _, words_new = await raise_incident(db, words_kind, deal.id, {
            "words": findings, "categories": ", ".join(dict.fromkeys(f["category"] for f in findings)),
            "service_id": service.id})
    deal_id, number, created_at = deal.id, deal.number, deal.created_at
    await db.commit()
    print(f"[SERVICE] order {format_deal_number(number, created_at)} for service {service.code} from {uid}")
    if words_new and is_urgent(words_kind):
        background.add_task(notify_urgent, SessionLocal, words_kind)
    background.add_task(notify_user, service.owner_id, deal_id, Msg(
        "svc.order", title=service.title, name=current_user.get("first_name") or Msg("word.user"),
        payout=fmt_amount(service.payout_amount)))
    background.add_task(ws_ping, [service.owner_id, uid], deal_id)
    return {"deal_id": deal_id, "number": format_deal_number(number, created_at)}


@app.post("/api/services/{service_id}/status")
async def set_service_status(
    service_id: str,
    payload: ServiceStatusBody,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Pause / accept orders again / close forever. Owner only; orders already created are not affected."""
    service = await db.get(Service, service_id, with_for_update=True)
    if service is None:
        raise HTTPException(404, "service_not_found")
    if service.owner_id != str(current_user["id"]):
        raise HTTPException(403, "not_service_owner")
    if service.status == STATUS_CLOSED and payload.status != STATUS_CLOSED:
        raise HTTPException(409, "service_closed")
    if service.status != payload.status:
        service.status = payload.status
        service.status_changed_at = datetime.utcnow()
        await db.commit()
        print(f"[SERVICE] service {service.code}: {payload.status}")
    return {"status": service.status}


@app.post("/api/services/{code}/attachment/send")
async def send_service_attachment(
    code: str,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Send the "About the service" PDF to the chat with the bot - the client reads it before ordering."""
    service = await _service_by_code(db, code)
    if not service.attachment:
        raise HTTPException(404, "no_attachment")
    user = await upsert_user(db, current_user)
    await db.commit()
    caption = render(Msg("file.caption_service", title=service.title, sha256=service.attachment["sha256"]),
                     lang_for(user.language, user.language_code))
    try:
        await send_to_chat(user.telegram_id, service.attachment["file_id"], caption)
    except FileError as e:
        raise HTTPException(409 if str(e) == "bot_not_started" else 503, str(e))
    return {"ok": True}


@app.post("/api/deals/{deal_id}/customer_attachment/send")
async def send_customer_attachment(
    deal_id: str,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Send the PDF the client attached to a service order to the chat with the bot. To the parties and the dispute arbiter."""
    deal = await db.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(404, "Deal not found")
    uid = str(current_user["id"])
    party = uid in (deal.customer_id, deal.executor_id)
    arbiter = deal.dispute_opened_at is not None and await is_arbiter(db, uid)
    if not (party or arbiter):
        raise HTTPException(403, "Deal is not available")
    if not deal.customer_attachment:
        raise HTTPException(404, "no_attachment")
    user = await upsert_user(db, current_user)
    await db.commit()
    caption = render(Msg("file.caption_customer", title=deal.title,
                         number=format_deal_number(deal.number, deal.created_at),
                         sha256=deal.customer_attachment["sha256"]), lang_for(user.language, user.language_code))
    try:
        await send_to_chat(uid, deal.customer_attachment["file_id"], caption)
    except FileError as e:
        raise HTTPException(409 if str(e) == "bot_not_started" else 503, str(e))
    return {"ok": True}


# ---------------------------------------------------------------------------
# Addressed deal: personal link
# ---------------------------------------------------------------------------

def invite_link(code: str) -> str:
    return f"{MINI_APP_LINK}?startapp=invite_{code}"


async def new_invite_code(db: AsyncSession) -> str:
    for _ in range(5):
        code = secrets.token_urlsafe(9)   # 12 characters A-Z a-z 0-9 _ - (allowed in startapp)
        if (await db.execute(select(User.telegram_id).where(User.invite_code == code))).first() is None:
            return code
    raise HTTPException(500, "invite_code_collision")


@app.get("/api/me/invite")
async def get_invite(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """My invite link: whoever opens it and creates a deal creates it with me (I am the other party)."""
    user = await upsert_user(db, current_user)
    if not user.invite_code:
        user.invite_code = await new_invite_code(db)
        await db.commit()
    return {"code": user.invite_code, "link": invite_link(user.invite_code)}


@app.post("/api/me/invite/reset")
async def reset_invite(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Change the link (if it was forwarded to the wrong people): the old one stops working."""
    user = await upsert_user(db, current_user)
    user.invite_code = await new_invite_code(db)
    await db.commit()
    return {"code": user.invite_code, "link": invite_link(user.invite_code)}


@app.get("/api/invite/{code}")
async def invite_info(
    code: str,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Whose invitation this is - for the "Deal with ..." form header."""
    inviter = (await db.execute(select(User).where(User.invite_code == code))).scalar_one_or_none()
    if inviter is None:
        raise HTTPException(404, "invite_not_found")
    return {"inviter": user_dto(inviter), "is_me": inviter.telegram_id == str(current_user["id"])}


# ---------------------------------------------------------------------------
# GROW-05 "Deal passport": facts from the deal log, hidden by default (app/passport.py)
# ---------------------------------------------------------------------------

def passport_link(code: str) -> str:
    return f"{MINI_APP_LINK}?startapp=passport_{code}"


async def my_passport_dto(db: AsyncSession, user: User) -> dict:
    return {
        "public": user.passport_public,
        "code": user.passport_code if user.passport_public else None,
        "link": passport_link(user.passport_code) if user.passport_public and user.passport_code else None,
        "facts": await passport.facts_for(db, user),   # to yourself - always (a preview of what others will see)
    }


@app.get("/api/me/passport")
async def get_my_passport(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """My passport: whether it is shown, the link and the facts (preview)."""
    user = await upsert_user(db, current_user)
    await db.commit()
    return await my_passport_dto(db, user)


@app.post("/api/me/passport")
async def set_my_passport(
    payload: PassportPref,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Show or hide the passport. The link code is issued on first enable and never changes afterwards:
    hide and show again - the old link works again (it may already be in a portfolio)."""
    user = await upsert_user(db, current_user)
    if payload.public and not user.passport_code:
        user.passport_code = await passport.new_passport_code(db)
    if user.passport_public != payload.public:
        passport.mark_changed(user, payload.public)
        print(f"[PASSPORT] {user.telegram_id} {'showed' if payload.public else 'hid'} the deal passport")
    await db.commit()
    return await my_passport_dto(db, user)


@app.get("/api/public/passport/{code}")
async def public_passport(code: str, db: AsyncSession = Depends(get_db)):
    """Public passport - no auth (the page also opens in a regular browser). Hidden and non-existent ones
    answer the same way (404) so the response does not reveal whether such a person exists. Rate - as for other
    public requests (RATE_PUBLIC_PER_MIN per address, app/ratelimit.py)."""
    if not passport.CODE_RE.match(code):
        raise HTTPException(404, "passport_not_found")
    user = (await db.execute(select(User).where(User.passport_code == code))).scalar_one_or_none()
    if user is None or not user.passport_public:
        raise HTTPException(404, "passport_not_found")
    return {"user": passport.public_user(user), "facts": await passport.facts_for(db, user)}


@app.post("/api/me/language")
async def set_language(
    payload: LanguagePref,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Language from Profile - the bot writes to this user in it (app/bot_texts.py). system - as in Telegram."""
    user = await upsert_user(db, current_user)
    user.language = None if payload.language == "system" else payload.language
    await db.commit()
    return {"success": True, "language": payload.language}


@app.post("/api/me/terms")
async def accept_terms(
    payload: TermsAccept,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """The user accepted the service rules. Only the current version is accepted - the one on screen now."""
    if payload.version != TERMS_VERSION:
        raise HTTPException(409, "terms_version_outdated")
    user = await upsert_user(db, current_user)
    if user.terms_version != TERMS_VERSION:
        user.terms_version, user.terms_accepted_at = TERMS_VERSION, datetime.utcnow()
    await db.commit()
    print(f"[TERMS] {user.telegram_id} accepted rules version {TERMS_VERSION}")
    return {"success": True, "terms_version": TERMS_VERSION}


async def require_arbiter(db: AsyncSession, current_user: dict) -> str:
    uid = str(current_user["id"])
    if not await is_arbiter(db, uid):
        raise HTTPException(403, "arbiters_only")
    return uid


def require_owner(current_user: dict) -> str:
    uid = str(current_user["id"])
    if not is_owner(uid):
        raise HTTPException(403, "owner_only")
    return uid


def dispute_row(d: Deal, uid: str, names: dict[str, str]) -> dict:
    return {
        "id": d.id,
        "number": format_deal_number(d.number, d.created_at),
        "title": d.title,
        "amount": fmt_amount(d.amount),
        "status": d.status,
        "opened_at": iso(d.dispute_opened_at),
        "opened_by": d.dispute_opened_by,
        "deadline": iso(d.dispute_deadline),
        "arbiter": {"is_me": d.arbiter_id == uid, "name": names.get(d.arbiter_id)} if d.arbiter_id else None,
        "is_party": uid in (d.customer_id, d.executor_id),   # an arbiter cannot decide their own deal
        "status_changed_at": iso(d.status_changed_at),
    }


@app.get("/api/arbiter/disputes")
async def arbiter_disputes(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Disputes for arbiters: open ones (oldest first) and the 50 latest resolved."""
    uid = await require_arbiter(db, current_user)
    open_deals = (await db.execute(
        select(Deal).where(Deal.status == "disputed").order_by(Deal.dispute_opened_at.asc().nulls_first())
    )).scalars().all()
    resolved = (await db.execute(
        select(Deal).where(Deal.dispute_opened_at.is_not(None), Deal.status != "disputed")
        .order_by(Deal.status_changed_at.desc()).limit(50)
    )).scalars().all()
    names = await user_names(db, [d.arbiter_id for d in [*open_deals, *resolved]])
    return {
        "open": [dispute_row(d, uid, names) for d in open_deals],
        "resolved": [dispute_row(d, uid, names) for d in resolved],
    }


@app.get("/api/admin/arbiters")
async def list_arbiters(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Owner: active arbiters (the owner first) and how many open cases each has."""
    require_owner(current_user)
    rows = (await db.execute(
        select(Staff).options(selectinload(Staff.user))
        .where(Staff.role == ROLE_ARBITER, Staff.removed_at.is_(None)).order_by(Staff.added_at)
    )).scalars().all()
    open_cases = (await db.execute(select(Deal.arbiter_id).where(Deal.status == "disputed"))).scalars().all()
    count = lambda tid: sum(1 for a in open_cases if a == tid)
    owner = await db.get(User, OWNER_ID)
    arbiters = [{
        "telegram_id": OWNER_ID,
        "name": display_name(owner) if owner else OWNER_ID,
        "is_owner": True,
        "added_at": None,
        "open_cases": count(OWNER_ID),
    }]
    arbiters += [{
        "telegram_id": r.telegram_id,
        "name": display_name(r.user) if r.user else r.telegram_id,
        "is_owner": False,
        "added_at": iso(r.added_at),
        "open_cases": count(r.telegram_id),
    } for r in rows if r.telegram_id != OWNER_ID]
    return {"arbiters": arbiters}


@app.get("/api/admin/staff")
async def list_staff(
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Owner: all active staff with their roles (the owner first, with all roles)."""
    require_owner(current_user)
    rows = (await db.execute(
        select(Staff).options(selectinload(Staff.user)).where(Staff.removed_at.is_(None)).order_by(Staff.added_at)
    )).scalars().all()
    open_cases = (await db.execute(select(Deal.arbiter_id).where(Deal.status == "disputed"))).scalars().all()
    people: dict[str, dict] = {}
    if OWNER_ID:
        owner = await db.get(User, OWNER_ID)
        people[OWNER_ID] = {"telegram_id": OWNER_ID, "name": display_name(owner) if owner else OWNER_ID,
                            "is_owner": True, "roles": list(ROLES), "added_at": None}
    for r in rows:
        if r.telegram_id == OWNER_ID:
            continue
        person = people.setdefault(r.telegram_id, {
            "telegram_id": r.telegram_id, "name": display_name(r.user) if r.user else r.telegram_id,
            "is_owner": False, "roles": [], "added_at": iso(r.added_at),
        })
        person["roles"].append(r.role)
    for person in people.values():
        person["roles"] = [x for x in ROLES if x in person["roles"]]
        person["open_cases"] = sum(1 for a in open_cases if a == person["telegram_id"])
    return {"staff": list(people.values()), "roles": list(ROLES)}


ROLE_WELCOME = {ROLE_ARBITER: Msg("staff.welcome_arbiter"), ROLE_DISPATCHER: Msg("staff.welcome_dispatcher"),
                ROLE_DEPUTY: Msg("staff.welcome_deputy"), ROLE_ANALYST: Msg("staff.welcome_analyst")}
ROLE_BYE = {ROLE_ARBITER: Msg("staff.bye_arbiter"), ROLE_DISPATCHER: Msg("staff.bye_dispatcher"),
            ROLE_DEPUTY: Msg("staff.bye_deputy"), ROLE_ANALYST: Msg("staff.bye_analyst")}


@app.post("/api/admin/staff")
async def add_staff_role(
    payload: StaffAdd,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """The owner grants a role to a person by Telegram ID. One person may have several roles."""
    owner_id = require_owner(current_user)
    tid, role = payload.telegram_id, payload.role
    if tid == owner_id:
        raise HTTPException(400, "owner_has_all_roles")
    if not await db.get(User, tid):
        raise HTTPException(404, "user_not_found")   # the person must have opened AmberShell at least once
    if role in await roles_of(db, tid):
        raise HTTPException(409, "already_has_role")
    db.add(Staff(telegram_id=tid, role=role, added_by=owner_id, added_at=datetime.utcnow()))
    await db.commit()
    print(f"[STAFF] {owner_id} granted role {role} to user {tid}")
    background.add_task(send_bot_message, tid, ROLE_WELCOME[role], None)
    return {"success": True}


async def revoke_role(db: AsyncSession, owner_id: str, telegram_id: str, row: Staff) -> list[tuple[str, str]]:
    """Revoke one active role (a staff row). Arbiter - their open cases are released (deal log);
    dispatcher - their open incidents are released. Returns the released disputes (id, title)."""
    row.removed_at, row.removed_by = datetime.utcnow(), owner_id
    freed = []
    if row.role == ROLE_ARBITER:
        cases = (await db.execute(
            select(Deal).where(Deal.status == "disputed", Deal.arbiter_id == telegram_id).with_for_update()
        )).scalars().all()
        for deal in cases:
            deal.arbiter_id = None
            system_event(db, deal, "case_unassigned")
            freed.append((deal.id, deal.title))
    elif row.role == ROLE_DISPATCHER:   # the deputy and the analyst have no cases of their own
        incidents = (await db.execute(
            select(Incident).where(Incident.status == STATUS_OPEN, Incident.assignee_id == telegram_id)
            .with_for_update()
        )).scalars().all()
        for incident in incidents:
            incident.assignee_id, incident.taken_at = None, None
    return freed


def after_revoke(background: BackgroundTasks, telegram_id: str, roles: list[str], freed: list[tuple[str, str]]) -> None:
    for role in roles:
        background.add_task(send_bot_message, telegram_id, ROLE_BYE[role], None)
    for deal_id, title in freed:
        background.add_task(notify_arbiters_new_dispute, deal_id, Msg("staff.case_freed", title=title))


@app.delete("/api/admin/staff/{telegram_id}/{role}")
async def remove_staff_role(
    telegram_id: str,
    role: str,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Revoke one role (a checkbox in Staff)."""
    owner_id = require_owner(current_user)
    if telegram_id == owner_id:
        raise HTTPException(400, "cannot_remove_owner")
    if role not in ROLES:
        raise HTTPException(400, "unknown_role")
    row = (await db.execute(
        select(Staff).where(Staff.telegram_id == telegram_id, Staff.role == role,
                            Staff.removed_at.is_(None)).with_for_update()
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "role_not_found")
    freed = await revoke_role(db, owner_id, telegram_id, row)
    await db.commit()
    print(f"[STAFF] {owner_id} revoked role {role} from {telegram_id}, cases released: {len(freed)}")
    after_revoke(background, telegram_id, [role], freed)
    return {"success": True, "freed_cases": len(freed)}


@app.delete("/api/admin/staff/{telegram_id}")
async def remove_staff(
    telegram_id: str,
    background: BackgroundTasks,
    current_user: dict = Depends(verify_telegram_init_data),
    db: AsyncSession = Depends(get_db),
):
    """Remove a staff member: revoke all their roles at once (staff rows are not deleted - they remain a log)."""
    owner_id = require_owner(current_user)
    if telegram_id == owner_id:
        raise HTTPException(400, "cannot_remove_owner")
    rows = (await db.execute(
        select(Staff).where(Staff.telegram_id == telegram_id, Staff.removed_at.is_(None)).with_for_update()
    )).scalars().all()
    if not rows:
        raise HTTPException(404, "role_not_found")
    freed = []
    for row in rows:
        freed += await revoke_role(db, owner_id, telegram_id, row)
    await db.commit()
    roles = [r.role for r in rows]
    print(f"[STAFF] {owner_id} removed staff member {telegram_id} (roles: {', '.join(roles)}), cases released: {len(freed)}")
    after_revoke(background, telegram_id, roles, freed)
    return {"success": True, "freed_cases": len(freed)}


# ---------------------------------------------------------------------------
# SEC-11: public deal check (the /official page, also opens outside Telegram)
# ---------------------------------------------------------------------------

DEAL_NUMBER_RE = re.compile(r"^AS-(\d{4})-(\d{1,9})$", re.IGNORECASE)
# Exposed - only a coarse status group: "awaiting deposit" / "funded" / outcome
STATUS_GROUPS = {
    "created": "waiting_deposit", "requested": "waiting_deposit", "accepted": "waiting_deposit",
    "funding": "waiting_deposit", "funded": "funded", "in_progress": "funded", "submitted": "funded",
    "refund_requested": "funded", "disputed": "funded", "releasing": "funded", "refunding": "funded",
    "completed": "completed", "refunded": "refunded", "cancelled": "cancelled",
}


@app.get("/api/public/deal-check")
async def public_deal_check(number: str, amount: str, db: AsyncSession = Depends(get_db)):
    """A check "does such a deal really exist and is it funded" - against scammers who send screenshots
    "I paid via the escrow". Both the number AND the amount are required: numbers are sequential, with the number alone
    anyone could enumerate all deals and learn their statuses. The response is only the status group, without title,
    parties or addresses. Rate - at most RATE_PUBLIC_PER_MIN requests per minute from one address (app/ratelimit.py)."""
    m = DEAL_NUMBER_RE.match(number.strip())
    try:
        amt = Decimal(amount.strip().replace(",", ".").replace(" ", ""))
    except (InvalidOperation, ValueError):
        amt = None
    if not m or amt is None or not amt.is_finite() or amt <= 0:
        raise HTTPException(400, "bad_query")
    year, num = int(m.group(1)), int(m.group(2))
    deal = (await db.execute(select(Deal).where(Deal.number == num))).scalar_one_or_none()
    if deal is None or deal.created_at.year != year or deal.amount != amt:
        return {"found": False}
    return {"found": True, "number": format_deal_number(deal.number, deal.created_at),
            "status_group": STATUS_GROUPS.get(deal.status, "waiting_deposit")}


# ---------------------------------------------------------------------------
# WebSocket (auth via initData as the first message)
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        msg = json.loads(raw)
        if msg.get("type") != "auth":
            raise ValueError("auth expected")
        user = validate_init_data(msg.get("initData", ""))
    except Exception as e:
        print("[WS] auth failed:", e)
        try:
            await websocket.close(code=4401)
        except Exception:
            pass
        return

    telegram_id = str(user["id"])
    await manager.connect(telegram_id, websocket)
    analytics.note_online(manager)   # online peak between 5-minute samples
    await websocket.send_json({"event": "authenticated"})
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(telegram_id, websocket)
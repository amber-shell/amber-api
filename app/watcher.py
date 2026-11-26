"""Watcher: reads the blockchain and reflects in the database what happened without a platform request (deposits, late
transfers).

A separate `watcher` service in docker-compose (`python -m app.watcher`), the same image, WITHOUT a key: read only.
Rule: the backend sets "Funded" only itself, after reading the escrow - never from the frontend's word.

What it does:
    1. Every DEPOSIT_POLL sec - `accepted` deals with an escrow: escrow FUNDED -> deal `funded`
       (deposit_confirmed event), bot messages, a screen signal. Escrow state -> mirror `deals.escrow_state`.
    2. Every RECONCILE_POLL sec - open deals after the deposit: reconcile "status in the DB <-> escrow state".
       Mismatch -> `status_mismatch` incident in Control (gone - the incident closes itself).
    3. Balance of the escrow USDT wallet (jetton wallet, a free read):
       - the deal awaits a deposit, but money arrived "silently" (no notification): exactly the required amount ->
         ConfirmDeposit operation, a wrong amount -> ReturnToCustomer (return everything to the customer);
       - a closed deal, but money in the wallet: the escrow itself flagged a failed transfer -> RetryTransfer;
         a cancelled or refunded escrow -> ReturnToCustomer (either way it goes to the customer);
         a released escrow (RELEASED) -> `funds_after_release` incident: it may be a payout to the executor that
         failed on the way, or a late transfer from the customer - the balance does not tell; a human decides (the
         owner, with buttons).
       Deals closed within the last RECENT_DAYS days are checked every RECENT_CLOSED_POLL sec, all of them - once a day.
    4. Every OPERATOR_POLL sec - GRAM balance of the operator wallet; low -> urgent incident.
    5. SEC-15, as a separate task every AML_SWEEP sec (slow TonAPI does not delay deposits):
       AML check of the parties after "Accept" and of the actual deposit senders (app/aml_flow.py); once a day -
       a fresh OFAC sanctions list.

Protection against hasty actions: a condition must hold for STABLE_FOR sec (money may be "in flight": the deposit
notification follows the transfer, a payout leaves the wallet a few seconds after Release); for a deal with any
unfinished operation the watcher does nothing (the worker is changing something right now). Every action runs under
the deal row lock, and the operation is enqueued in the same transaction as the Control record.
"""
import asyncio
import os
import time
import traceback
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from ton_core import Address

from app import gas_ledger
from app.chain.client import get_network, make_toncenter_client
from app.chain.config import CHAIN_ENABLED, CHAIN_MODE, platform_addresses
from app.chain.deal_escrow import (
    OP_ACTIVE, OP_CONFIRM, OP_RETRY_FEE, OP_RETRY_PAYOUT, OP_RETRY_REFUND, OP_RETURN, enqueue, ensure_emergency,
)
from app.chain.escrow_reader import (
    FAILED_FEE, FAILED_PAYOUT, FAILED_REFUND, STATE_AWAITING_DEPOSIT, STATE_CANCELLED, STATE_FUNDED,
    STATE_INITIALIZING, STATE_REFUNDED, STATE_RELEASED, read_escrow, read_jetton_balance, to_usdt,
)
from app.chain.operator_wallet import GRAM
from app.database import engine
from app.deal_state import load_deal_locked, start_work_clock, system_transition
from app.incidents import (
    STATUS_OPEN, get_state, is_urgent, notify_urgent, raise_incident, record_auto, resolve_open, set_state,
)
from app import operator_funds
from app import heartbeat
from app import aml, aml_flow
from app.models import ChainOperation, Deal, Incident, SystemState
from app.bot_texts import Msg
from app.notifications import send_bot_message, signal_deal_updated
from app.terms import to_units

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

DEPOSIT_POLL = 10           # sec: how often to check deals awaiting a deposit (the most visible to the user)
RECONCILE_POLL = 60         # sec: reconcile open deals and deposits without a notification (wallet balance)
RECENT_CLOSED_POLL = 300    # sec: recently closed deals (late deposits most often arrive right after a cancel);
                            # a late transfer is returned within 5 + 3 min at most
RECENT_DAYS = 3
FULL_SCAN_EVERY = 86400     # sec: all escrows, including long-closed ones
OPERATOR_POLL = 600         # sec: operator wallet balance
STABLE_FOR = 180            # sec: how long a condition must hold before acting
OPERATOR_LOW_BALANCE = int(float(os.getenv("OPERATOR_LOW_BALANCE", "1")) * GRAM)  # alarm threshold, GRAM

# Which escrow state is acceptable for each deal status (everything else is a mismatch)
EXPECTED = {
    "accepted": {STATE_INITIALIZING, STATE_AWAITING_DEPOSIT, STATE_FUNDED},  # FUNDED - a deposit we are about to see
    "funded": {STATE_FUNDED},
    "in_progress": {STATE_FUNDED},
    "refund_requested": {STATE_FUNDED},   # "Refund", 48 h for the executor to respond
    "submitted": {STATE_FUNDED},
    "disputed": {STATE_FUNDED},
    "releasing": {STATE_FUNDED, STATE_RELEASED},   # RELEASED - the worker is about to confirm
    "refunding": {STATE_FUNDED, STATE_REFUNDED},
    # Closed. cancelled + REFUNDED - the emergency exit of a cancelled escrow fired (legitimate);
    # cancelled + AWAITING/INITIALIZING - Cancel is still queued (such deals are skipped while there is an operation).
    "completed": {STATE_RELEASED},
    "refunded": {STATE_REFUNDED},
    "cancelled": {STATE_CANCELLED, STATE_REFUNDED},
}
RECONCILE_STATUSES = ["funded", "in_progress", "refund_requested", "submitted", "disputed", "releasing",
                      "refunding"]
CLOSED_STATUSES = ["completed", "refunded", "cancelled"]

# Memory of since when a condition has been observed (deal_id, key) - for STABLE_FOR. A restart resets it:
# this only delays the action, never speeds it up.
_seen_since: dict[tuple[str, str], float] = {}
# Closed deals that must be rechecked often until the condition settles or resolves
_watchlist: set[str] = set()


def log(msg: str) -> None:
    print(f"[WATCHER] {datetime.utcnow():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def fmt(units: int) -> str:
    # format(..., "f"): without it normalize() turns 100 into "1E+2"
    return format(to_usdt(units).normalize(), "f")


# ---------------------------------------------------------------------------------------------------------------
# Decisions - pure functions (covered by tests/test_watcher_rules.py)

def awaiting_action(amount: int, jetton_balance: int) -> str | None:
    """The escrow awaits a deposit, there was no notification. What to do with the money in the wallet: 'confirm' / 'return' / None."""
    if jetton_balance <= 0:
        return None
    return "confirm" if jetton_balance == amount else "return"


def closed_actions(state: int, flags: int, amount: int, payout: int, fee: int, jetton_balance: int) -> list[str]:
    """A closed escrow with money in the wallet. List of actions: retry_payout / retry_fee / retry_refund / return / incident.

    First - retries of transfers flagged by the escrow itself, if there is enough money for them. The remainder is handled
    only when there are no retries (after they complete, the next check sees the remainder again).
    A flag without money (e.g. an emergency refund from an empty cancelled escrow) - nothing to retry, no noise.
    """
    actions: list[str] = []
    left = jetton_balance
    if state == STATE_RELEASED:
        if flags & FAILED_PAYOUT and left >= payout > 0:
            actions.append("retry_payout")
            left -= payout
        if flags & FAILED_FEE and left >= fee > 0:
            actions.append("retry_fee")
            left -= fee
        if left > 0 and not actions:
            actions.append("incident")
    elif state == STATE_REFUNDED:
        if flags & FAILED_REFUND and left >= amount > 0:
            actions.append("retry_refund")
            left -= amount
        if left > 0 and not actions:
            actions.append("return")
    elif state == STATE_CANCELLED:
        if left > 0:
            actions.append("return")
    return actions


EMERGENCY_TOLERANCE = 60   # sec: tolerance when comparing the escrow emergency deadline with what we set


def emergency_moved(escrow_at: int, target: int | None, known: int | None) -> bool:
    """OPS-04: the emergency deadline in the escrow is later than anything the platform set (the `emergency_target` and
    the last known `emergency_at`) - so someone with the operator or arbiter key moved it bypassing the queue.
    This is a sign of key theft: it could disable the customer's emergency exit. Pure function (tests)."""
    allowed = max(target or 0, known or 0)
    return allowed > 0 and escrow_at > allowed + EMERGENCY_TOLERANCE


def stable(deal_id: str, key: str, now: float | None = None) -> bool:
    """Has the condition (deal_id, key) been observed for STABLE_FOR sec already? The first observation is remembered."""
    now = time.monotonic() if now is None else now
    started = _seen_since.setdefault((deal_id, key), now)
    return now - started >= STABLE_FOR


def forget(deal_id: str) -> None:
    for k in [k for k in _seen_since if k[0] == deal_id]:
        del _seen_since[k]


# ---------------------------------------------------------------------------------------------------------------
# Database

async def deals_with_escrow(statuses: list[str], changed_after: datetime | None = None) -> list[tuple[str, str]]:
    async with SessionLocal() as db:
        stmt = (select(Deal.id, Deal.escrow_address)
                .where(Deal.status.in_(statuses), Deal.escrow_address.is_not(None))
                .order_by(Deal.status_changed_at))
        if changed_after is not None:
            stmt = stmt.where(Deal.status_changed_at > changed_after)
        rows = (await db.execute(stmt)).all()
    return [(r[0], r[1]) for r in rows]


async def has_any_active(db, deal_id: str) -> bool:
    row = (await db.execute(select(ChainOperation.id).where(
        ChainOperation.deal_id == deal_id, ChainOperation.status.in_(OP_ACTIVE)))).first()
    return row is not None


async def incident(kind: str, deal_id: str | None, details: dict) -> None:
    """Open an incident (or record a repeat). Urgent ones - a message to dispatchers (at most once an hour)."""
    async with SessionLocal() as db:
        _, created = await raise_incident(db, kind, deal_id, details)
        await db.commit()
    if created:
        log(f"INCIDENT {kind}: deal {deal_id}: {details}")
        if is_urgent(kind):
            await notify_urgent(SessionLocal, kind)


async def resolve_if_open(kind: str, deal_id: str | None, note: str) -> None:
    async with SessionLocal() as db:
        if await resolve_open(db, kind, deal_id, note):
            await db.commit()
            log(f"incident {kind} for deal {deal_id} resolved: {note}")


async def enqueue_auto(deal_id: str, op_kind: str, params: dict | None, incident_kind: str,
                       details: dict, note: str) -> bool:
    """Enqueue an emergency operation and record in Control that the system took it on. Under the deal lock:
    if the deal already has an unfinished operation - do nothing (the worker is changing something right now)."""
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        if deal is None or await has_any_active(db, deal_id):
            await db.rollback()
            return False
        enqueue(db, deal_id, op_kind, params)
        record_auto(db, incident_kind, deal_id, details, note)
        await db.commit()
    log(f"deal {deal_id}: enqueued operation {op_kind} {params or ''} - {note}")
    return True


async def open_incident_deals(kind: str) -> set[str]:
    async with SessionLocal() as db:
        rows = (await db.execute(select(Incident.deal_id).where(
            Incident.kind == kind, Incident.status == STATUS_OPEN, Incident.deal_id.is_not(None)))).scalars().all()
    return set(rows)


# ---------------------------------------------------------------------------------------------------------------
# Reading the escrow

async def read_state(client, address: str):
    """Escrow data or None (the escrow is not on the network - the deploy is in flight or was never sent)."""
    try:
        return await read_escrow(client, Address(address))
    except Exception:
        info = await client.get_info(Address(address))
        if info.state.value != "active":
            return None
        raise


# ---------------------------------------------------------------------------------------------------------------
# 1. Deposit with a notification

async def confirm_deposit(deal_id: str, data) -> None:
    """Escrow FUNDED while the deal is still accepted -> `funded`. Under the lock with a recheck (it may have been cancelled)."""
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        if deal is None or deal.status != "accepted":
            await db.rollback()
            return
        if to_units(deal.amount) != data.amount:
            # Should not happen: the amount was baked into the escrow from this same deal. Do not touch, a human is needed.
            await db.rollback()
            await incident("amount_mismatch", deal_id, {"db_amount": str(deal.amount), "escrow_amount": fmt(data.amount)})
            return
        system_transition(db, deal, "deposit_confirmed", "funded", {"escrow_address": deal.escrow_address})
        deal.escrow_state = data.state
        # From now on the work deadline runs; the escrow emergency deadline must cover it (+30 days).
        # Usually it already does (the initial deadline includes the deposit window) - then no operation is enqueued.
        start_work_clock(deal, datetime.utcnow())
        await ensure_emergency(db, deal, deal.work_deadline)
        deadline = deal.work_deadline.strftime("%d.%m.%Y %H:%M UTC")
        executor_id, customer_id, title = deal.executor_id, deal.customer_id, deal.title
        amount = fmt(data.amount)
        await signal_deal_updated(db, deal.id)
        await db.commit()
    forget(deal_id)
    log(f"deal {deal_id}: deposit {amount} USDT in the escrow -> funded")
    await send_bot_message(executor_id, Msg("watch.deposit_executor", title=title, amount=amount, deadline=deadline),
                           deal_id)
    await send_bot_message(customer_id, Msg("watch.deposit_customer", title=title), deal_id)


async def update_mirror(deal_id: str, state: int) -> None:
    """Only the escrow_state mirror (no status change), if it changed."""
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        if deal is None or deal.escrow_state == state:
            await db.rollback()
            return
        deal.escrow_state = state
        await signal_deal_updated(db, deal.id)
        await db.commit()


async def check_deposits(client, look_into_cells: bool) -> None:
    """Deals awaiting a deposit. look_into_cells - also check the USDT wallet balance (deposit without a notification)."""
    for deal_id, address in await deals_with_escrow(["accepted"]):
        try:
            data = await read_state(client, address)
            if data is None:
                continue
            if data.state == STATE_FUNDED:
                await confirm_deposit(deal_id, data)
                continue
            await update_mirror(deal_id, data.state)
            if data.state not in EXPECTED["accepted"]:
                await incident("status_mismatch", deal_id, {"status": "accepted", "escrow_state": data.state_name})
            elif look_into_cells and data.state == STATE_AWAITING_DEPOSIT and data.jetton_wallet is not None:
                await check_silent_deposit(client, deal_id, data)
        except Exception as e:
            log(f"deal {deal_id}: cannot read the escrow: {e}")


async def check_silent_deposit(client, deal_id: str, data) -> None:
    balance = await read_jetton_balance(client, data.jetton_wallet)
    action = awaiting_action(data.amount, balance)
    if action is None:
        forget(deal_id)
        return
    if not stable(deal_id, f"awaiting:{balance}"):
        log(f"deal {deal_id}: {fmt(balance)} in the USDT wallet without a notification - waiting {STABLE_FOR} sec (may be in flight)")
        return
    if action == "confirm":
        await enqueue_auto(deal_id, OP_CONFIRM, None, "silent_deposit_confirmed",
                           {"amount": fmt(balance)},
                           f"Deposit {fmt(balance)} USDT arrived without a notification - ConfirmDeposit operation enqueued.")
    else:
        await enqueue_auto(deal_id, OP_RETURN, {"amount": balance}, "wrong_amount_returned",
                           {"amount": fmt(balance), "expected": fmt(data.amount)},
                           f"{fmt(balance)} USDT arrived instead of {fmt(data.amount)} without a notification - "
                           f"operation enqueued to return everything to the customer.")


# ---------------------------------------------------------------------------------------------------------------
# 2. Reconciling open deals

async def reconcile(client) -> None:
    mismatched = await open_incident_deals("status_mismatch")
    for deal_id, address in await deals_with_escrow(RECONCILE_STATUSES):
        try:
            await heartbeat.beat(SessionLocal, "watcher")
            data = await read_state(client, address)
            async with SessionLocal() as db:
                deal = await db.get(Deal, deal_id)
                status, target, known = deal.status, deal.emergency_target, deal.emergency_at
            if data is None:
                await incident("escrow_missing", deal_id, {"status": status})
                continue
            await update_mirror(deal_id, data.state)
            await judge_state(deal_id, status, data, mismatched)
            if emergency_moved(data.emergency_at, target, known):
                if stable(deal_id, f"emergency_moved:{data.emergency_at}"):
                    await incident("emergency_moved", deal_id, {
                        "emergency_human": datetime.utcfromtimestamp(data.emergency_at).strftime("%d.%m.%Y %H:%M UTC"),
                        "allowed_human": datetime.utcfromtimestamp(max(target or 0, known or 0)).strftime("%d.%m.%Y %H:%M UTC"),
                    })
        except Exception as e:
            log(f"deal {deal_id}: cannot read the escrow: {e}")


async def judge_state(deal_id: str, status: str, data, mismatched: set[str]) -> None:
    """Status in the DB <-> escrow state. Mismatch -> incident; gone -> the incident closes itself."""
    if data.state not in EXPECTED.get(status, set()):
        await incident("status_mismatch", deal_id, {"status": status, "escrow_state": data.state_name})
    elif deal_id in mismatched:
        await resolve_if_open("status_mismatch", deal_id, f"The mismatch is gone: {status} <-> {data.state_name}.")


# ---------------------------------------------------------------------------------------------------------------
# 3. Closed deals: money in the wallet of a closed escrow

async def check_closed(client, deals: list[tuple[str, str]]) -> None:
    mismatched = await open_incident_deals("status_mismatch")
    for deal_id, address in deals:
        try:
            await check_closed_one(client, deal_id, address, mismatched)
        except Exception as e:
            log(f"deal {deal_id}: cannot read the escrow: {e}")


async def check_closed_one(client, deal_id: str, address: str, mismatched: set[str]) -> None:
    await heartbeat.beat(SessionLocal, "watcher")   # the daily check of all escrows may take a while
    async with SessionLocal() as db:
        deal = await db.get(Deal, deal_id)
        status = deal.status
        busy = await has_any_active(db, deal_id)
    if busy:
        return   # the worker is still working on the deal (payout, cancel, WithdrawTon) - check later
    data = await read_state(client, address)
    if data is None:
        _watchlist.discard(deal_id)
        return   # the escrow was never created (cancelled before the deploy)
    await update_mirror(deal_id, data.state)
    await judge_state(deal_id, status, data, mismatched)
    if data.state not in (STATE_RELEASED, STATE_REFUNDED, STATE_CANCELLED) or data.jetton_wallet is None:
        _watchlist.discard(deal_id)
        return

    balance = await read_jetton_balance(client, data.jetton_wallet)
    actions = closed_actions(data.state, data.failed_transfers, data.amount, data.payout_amount, data.fee_amount,
                             balance)
    if not actions:
        forget(deal_id)
        _watchlist.discard(deal_id)
        if status == "completed":
            await resolve_if_open("funds_after_release", deal_id, "The escrow USDT wallet is empty.")
        return
    _watchlist.add(deal_id)
    if not stable(deal_id, f"closed:{data.state}:{data.failed_transfers}:{balance}"):
        log(f"deal {deal_id}: closed escrow {data.state_name}, {fmt(balance)} in the wallet - waiting {STABLE_FOR} sec")
        return

    details = {"escrow_state": data.state_name, "balance": balance, "balance_usdt": fmt(balance),
               "amount_usdt": fmt(data.amount), "payout_usdt": fmt(data.payout_amount), "fee_usdt": fmt(data.fee_amount),
               "failed_transfers": data.failed_transfers, "jetton_wallet": data.jetton_wallet.to_str(is_user_friendly=False)}
    first = actions[0]
    if first == "incident":
        await incident("funds_after_release", deal_id, details)
    elif first == "return":
        await enqueue_auto(deal_id, OP_RETURN, {"amount": balance}, "late_deposit_returned", details,
                           f"A closed escrow ({data.state_name}) held {fmt(balance)} USDT - "
                           f"operation enqueued to return it to the customer.")
    else:
        op = {"retry_payout": OP_RETRY_PAYOUT, "retry_fee": OP_RETRY_FEE, "retry_refund": OP_RETRY_REFUND}[first]
        await enqueue_auto(deal_id, op, None, "transfer_retried", details,
                           f"The escrow flagged a failed transfer (flags {data.failed_transfers}) - retry {op} enqueued.")


# ---------------------------------------------------------------------------------------------------------------
# 4. Operator wallet

async def check_operator(client) -> None:
    address = platform_addresses()["operator"]
    balance = (await client.get_info(address)).balance
    if balance < OPERATOR_LOW_BALANCE:
        await incident("operator_low_balance", None, {"balance_gram": f"{balance / GRAM:.4f}",
                                                      "threshold_gram": f"{OPERATOR_LOW_BALANCE / GRAM:.2f}"})
    else:
        await resolve_if_open("operator_low_balance", None, f"Operator balance {balance / GRAM:.4f} GRAM - OK.")

    # "Days left" forecast (app/operator_funds.py): balance history and an early warning
    now = datetime.utcnow()
    async with SessionLocal() as db:
        state = operator_funds.add_sample(await get_state(db, operator_funds.STATE_KEY), balance, now)
        state["address"] = aml_flow.display(address.to_str(is_user_friendly=False), get_network())
        await set_state(db, operator_funds.STATE_KEY, state)
        await db.commit()
    fc = operator_funds.forecast(state, now)
    if operator_funds.running_low(fc):
        await incident("operator_balance_forecast", None, {
            "balance_gram": f"{balance / GRAM:.4f}", "per_day_gram": f"{fc['per_day'] / GRAM:.4f}",
            "days_left": fc["days_left"], "forecast_days": operator_funds.FORECAST_DAYS})
    elif fc["days_left"] is None or fc["days_left"] >= operator_funds.FORECAST_DAYS:
        await resolve_if_open("operator_balance_forecast", None,
                              f"The operator's TON reserve is again enough for more than {operator_funds.FORECAST_DAYS:g} days.")


# ---------------------------------------------------------------------------------------------------------------
# 5. AML check (SEC-15)

AML_SWEEP = 120             # sec: how often to look for deals that need checking
AML_BATCH = 20              # deals per pass (TonAPI free ~1 request/sec, 3 requests per address)
OFAC_EVERY = timedelta(days=1)
OFAC_RETRY = 3600           # sec: failed to download OFAC - next attempt in an hour
_ofac_failed_at = 0.0


async def ofac_refresh_if_due() -> None:
    """OFAC sanctions list - once a day (a mark in the database: a restart does not download it again)."""
    global _ofac_failed_at
    if time.monotonic() - _ofac_failed_at < OFAC_RETRY and _ofac_failed_at:
        return
    async with SessionLocal() as db:
        row = await db.get(SystemState, aml.OFAC_STATE_KEY)
        fetched = (row.value or {}).get("fetched_at") if row else None
        if fetched and datetime.fromisoformat(fetched) > datetime.utcnow() - OFAC_EVERY:
            return
        try:
            value = await aml.refresh_ofac(db)
        except aml.SourceUnavailable as e:
            _ofac_failed_at = time.monotonic()
            log(f"AML: OFAC list not downloaded ({e}) - the old list stays, will retry in an hour")
            return
        await db.commit()
    log(f"AML: OFAC list updated - crypto addresses {value['total']}, of which TON: {len(value['ton'])}")


async def aml_sweep() -> None:
    """Deals where the AML check is not done yet (or last time a source did not respond): parties - after "Accept",
    senders - after the deposit."""
    now = datetime.utcnow()
    async with SessionLocal() as db:
        rows = (await db.execute(select(
            Deal.id, Deal.status, Deal.aml, Deal.customer_wallet, Deal.executor_wallet, Deal.escrow_address)
            .where(Deal.status.in_(aml_flow.ACCEPT_STATUSES)).order_by(Deal.status_changed_at))).all()
    todo: list[tuple[str, str]] = []
    for r in rows:
        done = r.aml or {}
        if (r.customer_wallet or r.executor_wallet) and aml_flow.needs_screen(done.get(aml_flow.CONTEXT_ACCEPT), now):
            todo.append((r.id, aml_flow.CONTEXT_ACCEPT))
        if (r.status in aml_flow.DEPOSIT_STATUSES and r.escrow_address
                and aml_flow.needs_screen(done.get(aml_flow.CONTEXT_DEPOSIT), now)):
            todo.append((r.id, aml_flow.CONTEXT_DEPOSIT))
    for deal_id, context in todo[:AML_BATCH]:
        await aml_flow.run_screen(SessionLocal, deal_id, context)


async def aml_loop() -> None:
    log(f"AML: mode {aml.AML_MODE}, deals checked every {AML_SWEEP} sec")
    while True:
        try:
            await ofac_refresh_if_due()
            await aml_sweep()
        except Exception:
            log("AML: loop error:\n" + traceback.format_exc())
        await asyncio.sleep(AML_SWEEP)


# ---------------------------------------------------------------------------------------------------------------

async def main() -> None:
    from app.startup_guard import check_startup
    check_startup("WATCHER")
    if not CHAIN_ENABLED:
        log(f"CHAIN_MODE={CHAIN_MODE}: blockchain is off, the watcher has nothing to do - only \"I am alive\" marks")
        while True:
            await heartbeat.beat(SessionLocal, "watcher")
            await heartbeat.check(SessionLocal, ("backend",))
            await asyncio.sleep(60)

    log(f"started: network {get_network()}, deposits every {DEPOSIT_POLL} sec, reconcile every {RECONCILE_POLL} sec, "
        f"recently closed every {RECENT_CLOSED_POLL} sec, all escrows once a day (and right after startup)")
    last = {"reconcile": 0.0, "recent": 0.0, "full": 0.0, "operator": 0.0, "heartbeat": 0.0, "gas": 0.0}
    aml_task = asyncio.create_task(aml_loop()) if aml.enabled() else None   # noqa: F841 - the reference keeps the task alive
    async with make_toncenter_client() as client:
        while True:
            now = time.monotonic()
            due = lambda key, every: now - last[key] >= every  # noqa: E731
            try:
                await heartbeat.beat(SessionLocal, "watcher")
                if due("heartbeat", 60):
                    await heartbeat.check(SessionLocal, ("backend",))   # OPS-04: the watcher watches the web API
                    last["heartbeat"] = now
                reconcile_due = due("reconcile", RECONCILE_POLL)
                await check_deposits(client, look_into_cells=reconcile_due)
                if reconcile_due:
                    await reconcile(client)
                    if _watchlist:
                        await check_closed(client, [d for d in await deals_with_escrow(CLOSED_STATUSES)
                                                    if d[0] in _watchlist])
                    last["reconcile"] = now
                if due("full", FULL_SCAN_EVERY):
                    deals = await deals_with_escrow(CLOSED_STATUSES)
                    log(f"daily check of all closed escrows: {len(deals)}")
                    await check_closed(client, deals)
                    last["full"] = last["recent"] = now
                elif due("recent", RECENT_CLOSED_POLL):
                    since = datetime.utcnow() - timedelta(days=RECENT_DAYS)
                    await check_closed(client, await deals_with_escrow(CLOSED_STATUSES, changed_after=since))
                    last["recent"] = now
                if due("operator", OPERATOR_POLL):
                    await check_operator(client)
                    last["operator"] = now
            except Exception:
                log("loop error:\n" + traceback.format_exc())
            if due("gas", gas_ledger.POLL):   # business analytics: gas spending from the operator wallet history
                last["gas"] = now
                try:
                    n = await gas_ledger.scan(SessionLocal, platform_addresses()["operator"].to_str(
                        is_user_friendly=False).upper())
                    if n:
                        log(f"gas: new operator transactions counted - {n}")
                except Exception as e:
                    log(f"gas: operator history not read ({type(e).__name__}: {e})")
            await asyncio.sleep(DEPOSIT_POLL)


if __name__ == "__main__":
    asyncio.run(main())

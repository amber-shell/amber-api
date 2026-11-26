"""Operator worker: executes operations from chain_operations - the only process with the operator key.

Started by the `operator` service in docker-compose (`python -m app.worker`), always running alongside the backend.

How one operation runs (strictly one at a time, in id order - the wallet has a single seqno counter):
    1. Read the escrow. If the desired result is ALREADY there (escrow already RELEASED etc.) - mark "done" without sending.
       This is the main protection against a double send after any failure.
    2. If the operation was already sent (status = sending) and less than RESEND_GRACE has passed - wait:
       the message may still be in flight. After RESEND_GRACE it is guaranteed dead (an external wallet message
       expires in 60 sec), and a retry is safe.
    3. Mark "sending" (attempts + 1, sent_at) and commit BEFORE sending - so that after a crash we know
       the send may have gone out.
    4. Send (escrow_ops: waits for seqno growth and the escrow state change).
    5. In one transaction: operation "done", deal mirror (escrow_state, status), log, the next
       operation (e.g. after Release - withdraw the remaining GRAM), screen signal; after commit - bot messages.
Send error -> the error text goes into the operation, it stays sending and is rechecked after RESEND_GRACE.
After MAX_ATTEMPTS - failed + `operation_failed` incident in Control (a human is needed).

relay_deposit - deliver a deposit signed by the customer's wallet and pay the gas.
Before every send - again: the deal awaits a deposit, the signature is not spent (wallet seqno), there is enough USDT
on the wallet, the request has not expired. Result - escrow FUNDED (then the watcher's usual "Funded" path).
The signature is spent but the escrow never became FUNDED - the operation is closed, the customer gets "sign again".

gas_topup - a customer wallet without SignMessage will send the transfer itself, the operator sends it TON for gas
beforehand (disabled by default, DEPOSIT_TOPUP_ENABLED). Before sending - again: the deal awaits a deposit, there is
enough USDT on the wallet, not enough TON of its own. TON is never sent twice: not confirmed - a human is needed.

faucet (testnet only, an operation without a deal): transfer of test tUSDT from the operator's USDT
wallet to the user's wallet. Done - when the recipient's balance reaches params.expect_min.

Emergency operations: ConfirmDeposit (deposit without a notification), ReturnToCustomer (money to the customer only),
RetryTransfer (retry a failed transfer; the contract sets the recipient and amount). The result of transfers is visible
in the escrow USDT wallet balance: before the FIRST send the worker stores in params.expect_left how much should
remain, and then considers the operation done when the balance drops to that value (protection against a repeat send).

SEC-02 - circuit breaker and payout pause (app/safety.py): right before every send that gives money to anyone
other than an escrow, the worker checks the pause and the hourly and daily USDT payout/refund limits. When exceeded -
it does not send, turns on the pause itself and opens a critical incident. While the pause is on, such operations wait
in the queue and do not block the others (deploy, cancel, emergency deadline extension keep working).
"""
import asyncio
import traceback
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from ton_core import Address

from app.chain.client import get_network, make_toncenter_client
from app.startup_guard import check_startup
from app.chain.config import CHAIN_ENABLED, CHAIN_MODE, platform_addresses
from app.chain.deal_escrow import (
    BALANCE_OPS, OP_ACTIVE, OP_CANCEL, OP_CONFIRM, OP_DEPLOY, OP_DONE, OP_EXTEND, OP_FAILED, OP_FAUCET, OP_REFUND,
    OP_RELAY, OP_RELEASE, OP_TOPUP,
    OP_RETRY_FEE, OP_RETRY_PAYOUT, OP_RETRY_REFUND, OP_RETURN, OP_SENDING, OP_SKIPPED, OP_WITHDRAW, RETRY_OPS,
    enqueue, enqueue_once, escrow_init_for_deal,
)
from app.chain.escrow_contract import RETRY_FEE, RETRY_PAYOUT, RETRY_REFUND
from app.chain.escrow_contract import escrow_address
from app.chain import escrow_ops
from app.chain.escrow_ops import EscrowOpError
from app.chain.escrow_reader import (
    STATE_AWAITING_DEPOSIT, STATE_CANCELLED, STATE_FUNDED, STATE_INITIALIZING, STATE_REFUNDED, STATE_RELEASED,
    EscrowData, read_escrow, read_jetton_balance,
)
from app.chain.operator_wallet import GRAM, OperatorSendError, load_operator_wallet
from app.database import engine
from app.deposit import (
    DEPOSIT_TOPUP_ENABLED, RELAY_VALUE, TOPUP_NEED, customer_jetton_wallet, relay_parts, relay_precheck, topup_precheck,
)
from app.deal_state import load_deal_locked, system_event, system_transition
from app.incidents import notify_urgent, raise_incident, resolve_incident
from app import safety
from app import heartbeat
from app import trust
from app import aml, aml_flow
from app.models import ChainOperation, Deal, DealEvent
from app.bot_texts import Msg
from app.notifications import send_bot_message, signal_deal_updated
from app.terms import USDT_UNITS, to_units
from app.money import deal_money

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

IDLE_SLEEP = 3            # sec: pause when the queue is empty or the operation is waiting
RESEND_GRACE = 180        # sec: after a send wait this long before considering it lost and retrying
MAX_ATTEMPTS = 3
DEPLOY_STUCK_AFTER = 600  # sec: the escrow was created but the minter never answered - a human is needed

# How much GRAM stays on a closed escrow after WithdrawTon (as in the contract) + a tolerance for "dust"
KEEP_CLOSED = GRAM // 100          # 0.01
KEEP_CANCELLED = 15 * GRAM // 100  # 0.15 - the cancelled escrow's GRAM reserve for an emergency refund
WITHDRAW_DUST = 3 * GRAM // 100    # less than 0.03 above the remainder - nothing to withdraw

# Escrow states in which the emergency deadline can still be moved (contract: until closed)
OPEN_STATES = (STATE_INITIALIZING, STATE_AWAITING_DEPOSIT, STATE_FUNDED)
CLOSED_STATES = (STATE_RELEASED, STATE_REFUNDED, STATE_CANCELLED)

# Retry operation kind -> kind in RetryTransfer
RETRY_KIND = {OP_RETRY_PAYOUT: RETRY_PAYOUT, OP_RETRY_FEE: RETRY_FEE, OP_RETRY_REFUND: RETRY_REFUND}
RETRY_LABEL = {OP_RETRY_PAYOUT: "payout to the executor", OP_RETRY_FEE: "fee", OP_RETRY_REFUND: "refund to the customer"}


def log(msg: str) -> None:
    print(f"[WORKER] {datetime.utcnow():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def fmt_units(units: int) -> str:
    return f"{units / USDT_UNITS:f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------------------------------------------
# Queue

_paused_seen: bool | None = None   # last seen pause state - so the log is written only on change


async def next_operation() -> tuple[int, str, str, dict | None, str, datetime | None, int] | None:
    """The oldest unfinished operation (without a long lock: there is one worker, sends go one at a time).
    SEC-02: during a pause, operations that give money away are skipped - they wait for the pause to lift and do not
    block the queue."""
    global _paused_seen
    async with SessionLocal() as db:
        paused = bool((await safety.get_pause(db)).get("on"))
        if paused != _paused_seen:
            if paused or _paused_seen is not None:
                log("PAYOUT PAUSE on: operations that give money away are waiting" if paused else "payout pause lifted")
            _paused_seen = paused
        op = (await db.execute(
            select(ChainOperation)
            .where(safety.runnable(paused, datetime.utcnow(), RESEND_GRACE))
            .order_by(ChainOperation.id)
            .limit(1)
        )).scalar_one_or_none()
        if op is None:
            return None
        return op.id, op.deal_id, op.kind, op.params, op.status, op.sent_at, op.attempts


async def update_op(op_id: int, **fields) -> None:
    async with SessionLocal() as db:
        op = await db.get(ChainOperation, op_id, with_for_update=True)
        for k, v in fields.items():
            setattr(op, k, v)
        await db.commit()


# ---------------------------------------------------------------------------------------------------------------
# Reading the escrow

async def read_escrow_safe(client, address: Address) -> EscrowData | None:
    """Escrow data or None if it is not on the network yet (the get-method fails on a non-existent contract)."""
    try:
        return await read_escrow(client, address)
    except Exception:
        info = await client.get_info(address)
        if info.state.value != "active":
            return None
        raise  # the contract exists but cannot be read - this is a real error


def is_done(kind: str, data: EscrowData | None, params: dict | None, balance: int | None,
            jetton_balance: int | None = None) -> bool:
    """The desired result is already on the blockchain - nothing needs to be sent."""
    if data is None:
        return False
    if kind in (OP_CONFIRM, OP_RELAY):
        return data.state == STATE_FUNDED
    if kind in BALANCE_OPS:
        # No expect_left before the first send - so it is definitely not done
        return (params is not None and "expect_left" in params and jetton_balance is not None
                and jetton_balance <= int(params["expect_left"]))
    if kind == OP_DEPLOY:
        return data.state != STATE_INITIALIZING
    if kind == OP_CANCEL:
        return data.state in (STATE_CANCELLED, STATE_REFUNDED)  # REFUNDED - an emergency refund fired
    if kind == OP_RELEASE:
        return data.state == STATE_RELEASED
    if kind == OP_REFUND:
        return data.state == STATE_REFUNDED
    if kind == OP_EXTEND:
        return data.emergency_at >= int(params["new_emergency_at"])
    if kind == OP_WITHDRAW:
        keep = KEEP_CANCELLED if data.state == STATE_CANCELLED else KEEP_CLOSED
        return balance is not None and balance <= keep + WITHDRAW_DUST
    raise ValueError(f"unknown operation kind {kind}")


# ---------------------------------------------------------------------------------------------------------------
# Completion: deal mirror, log, next operation, notifications

async def finish(op_id: int, deal_id: str, kind: str, data: EscrowData, result: str,
                 params: dict | None = None) -> None:
    messages: list[tuple[str, str]] = []  # (recipient, text) - sent after commit
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        op = await db.get(ChainOperation, op_id, with_for_update=True)
        op.status, op.result, op.done_at, op.last_error = OP_DONE, result, datetime.utcnow(), None
        deal.escrow_state = data.state
        title = deal.title

        if kind == OP_DEPLOY:
            system_event(db, deal, "escrow_deployed", {"escrow_address": deal.escrow_address})

        elif kind == OP_CANCEL:
            if data.state == STATE_CANCELLED:
                enqueue(db, deal.id, OP_WITHDRAW)

        elif kind == OP_RELEASE:
            if deal.status == "releasing":
                system_transition(db, deal, "release_confirmed", "completed")
                _, _, payout = deal_money(deal)   # both fee models (app/money.py)
                messages += [(deal.executor_id, Msg("pay.released_executor", title=title, payout=fmt_units(payout))),
                             (deal.customer_id, Msg("pay.released_customer", title=title))]
            enqueue(db, deal.id, OP_WITHDRAW)

        elif kind == OP_REFUND:
            if deal.status == "refunding":
                system_transition(db, deal, "refund_confirmed", "refunded")
                messages += [(deal.customer_id, Msg("pay.refunded_customer", title=title)),
                             (deal.executor_id, Msg("pay.refunded_executor", title=title))]
            enqueue(db, deal.id, OP_WITHDRAW)

        elif kind == OP_EXTEND:
            deal.emergency_at = data.emergency_at
            # The target grew after the send (one more extension) - enqueue the next operation.
            # flush: the current operation must become done before the new one is inserted (unique index "one active").
            if (deal.emergency_target or 0) > data.emergency_at and data.state in OPEN_STATES:
                await db.flush()
                enqueue(db, deal.id, OP_EXTEND)

        elif kind == OP_CONFIRM:
            # Then the usual path: the watcher sees FUNDED and sets "Funded" with messages to the parties
            system_event(db, deal, "deposit_silent_confirmed", {"amount": fmt_units(data.amount)})

        elif kind == OP_RETURN:
            amount = int((params or {}).get("amount", 0))
            system_event(db, deal, "funds_returned", {"amount": fmt_units(amount)})
            if deal.status == "accepted":
                text_ = Msg("work.wrong_amount", title=title, amount=fmt_units(amount), expected=fmt_units(data.amount))
            else:
                text_ = Msg("work.closed_return", title=title, amount=fmt_units(amount))
            messages.append((deal.customer_id, text_))
            if data.state in CLOSED_STATES:
                await db.flush()
                await enqueue_once(db, deal.id, OP_WITHDRAW)

        elif kind in RETRY_OPS:
            system_event(db, deal, "transfer_retried", {"transfer": kind,
                                                         "amount": fmt_units(int((params or {}).get("amount", 0)))})
            await db.flush()
            await enqueue_once(db, deal.id, OP_WITHDRAW)

        # The operation was enqueued by an owner button in Control - the incident closes when it completes
        incident_id = (params or {}).get("incident_id")
        if incident_id and result != "escrow_closed":
            await resolve_incident(db, int(incident_id), None, f"Operation {kind} completed (No. {op_id}).")

        await signal_deal_updated(db, deal.id)
        await db.commit()

    for user_id, text_ in messages:
        if user_id:
            await send_bot_message(user_id, text_, deal_id)


async def cancel_lost_race(op_id: int, deal_id: str, data: EscrowData) -> None:
    """The cancel lost the race: the deposit arrived before Cancel, the escrow is FUNDED -> full refund."""
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        op = await db.get(ChainOperation, op_id, with_for_update=True)
        op.status, op.result, op.done_at = OP_DONE, "funded_first", datetime.utcnow()
        deal.escrow_state = data.state
        system_transition(db, deal, "deposit_after_cancel", "refunding")
        enqueue(db, deal.id, OP_REFUND)
        customer_id, title = deal.customer_id, deal.title
        await signal_deal_updated(db, deal.id)
        await db.commit()
    await send_bot_message(customer_id, Msg("work.after_cancel", title=title), deal_id)


async def fail(op_id: int, error: str) -> None:
    """The operation cannot be done without a human: failed + an incident in Control."""
    log(f"operation {op_id} FAILED: {error}")
    async with SessionLocal() as db:
        op = await db.get(ChainOperation, op_id, with_for_update=True)
        op.status, op.last_error, op.done_at = OP_FAILED, error[:2000], datetime.utcnow()
        await raise_incident(db, "operation_failed", op.deal_id, {
            "op_id": op.id, "op_kind": op.kind, "attempts": op.attempts, "error": error[:500],
        })
        await db.commit()


async def safety_blocked(op_id: int, deal_id: str | None, kind: str, units: int = 0) -> bool:
    """SEC-02: True - sending is not allowed (pause or the circuit breaker tripped). The operation stays in the queue."""
    async with SessionLocal() as db:
        verdict, breach = await safety.gate(db, op_id=op_id, deal_id=deal_id, kind=kind, units=units)
        await db.commit()
    if verdict == "limit":
        log(f"CIRCUIT BREAKER: operation {op_id} ({kind}, {fmt_units(units)} USDT) exceeded limit {breach} - "
            "payouts paused, the owner is needed")
        await notify_urgent(SessionLocal, "safety_limit")
    elif verdict == "paused":
        log(f"operation {op_id} ({kind}): payout pause - waiting")
    return verdict is not None


async def aml_payout_check(op_id: int, deal_id: str) -> None:
    """SEC-15: the executor's wallet again before payout; the result goes to deals.aml["payout"] (one check per
    operation). In monitor only a record and an incident; in enforce red/yellow/"not checked" holds the payout (trust.py)."""
    if not aml.enabled():
        return
    async with SessionLocal() as db:
        deal = await db.get(Deal, deal_id)
        if deal is None or ((deal.aml or {}).get("payout") or {}).get("op_id") == op_id:
            return
    await aml_flow.run_screen(SessionLocal, deal_id, aml_flow.CONTEXT_PAYOUT, extra={"op_id": op_id})


async def review_hold(op_id: int, deal_id: str) -> bool:
    """True - hold the payout until a human confirms: the operation is marked review=required (the queue skips it),
    Control gets a payout_review incident with the reasons, the executor gets a "payout under review" message."""
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        # The payout was already rejected on review and the deal handed to an arbiter: this payout is the arbiter's decision
        # (a second human look), it is not held again for the same signals - otherwise a loop
        rejected = (await db.execute(select(DealEvent.id).where(
            DealEvent.deal_id == deal.id, DealEvent.action == "payout_review_rejected").limit(1))).first()
        reasons = [] if rejected else await trust.payout_review_reasons(db, deal)
        if not reasons:
            await db.rollback()
            return False
        _, _, payout = deal_money(deal)
        incident, created = await raise_incident(db, "payout_review", deal.id, {
            "reasons": reasons, "payout_usdt": fmt_units(payout), "op_id": op_id})
        await db.flush()
        op = await db.get(ChainOperation, op_id, with_for_update=True)
        op.params = {**(op.params or {}), "review": "required", "incident_id": incident.id,
                     "review_reasons": [r["code"] for r in reasons]}
        executor_id, title = deal.executor_id, deal.title
        await signal_deal_updated(db, deal.id)
        await db.commit()
    log(f"operation {op_id} (release, deal {deal_id}): PAYOUT UNDER REVIEW - {[r['code'] for r in reasons]}")
    if created:
        await notify_urgent(SessionLocal, "payout_review")
        await send_bot_message(executor_id, Msg("work.payout_review", title=title), deal_id)
    return True


async def skip(op_id: int, result: str) -> None:
    """The operation is no longer needed (e.g. the deal was already funded the usual way)."""
    await update_op(op_id, status=OP_SKIPPED, result=result, done_at=datetime.utcnow())


# ---------------------------------------------------------------------------------------------------------------
# Emergency operations

async def jetton_balance_of(client, kind: str, data: EscrowData | None) -> int | None:
    """Balance of the escrow USDT wallet - only for operations that need it."""
    if kind not in (OP_CONFIRM, *BALANCE_OPS) or data is None or data.jetton_wallet is None:
        return None
    return await read_jetton_balance(client, data.jetton_wallet)


async def load_params(op_id: int) -> dict | None:
    async with SessionLocal() as db:
        return (await db.get(ChainOperation, op_id)).params


async def check_emergency_op(op_id: int, kind: str, data: EscrowData, params: dict | None,
                             jetton_balance: int | None) -> bool | None:
    """Before sending: whether the operation is still valid. True - decided here (as in process), None - send.
    Before the FIRST transfer send stores params.amount and params.expect_left."""
    params = dict(params or {})
    if data.jetton_wallet is None:
        await fail(op_id, "the escrow has no USDT wallet address (the minter did not answer)")
        return True

    if kind == OP_CONFIRM:
        if data.state != STATE_AWAITING_DEPOSIT:
            await skip(op_id, f"state_{data.state}")   # cancelled or funded the usual way - not needed
            log(f"operation {op_id} (confirm): escrow in state {data.state_name} - not needed")
            return True
        if jetton_balance != data.amount:
            # The balance changed since enqueueing: the watcher will handle it again
            await skip(op_id, "balance_changed")
            log(f"operation {op_id} (confirm): {jetton_balance} in the wallet, exactly {data.amount} needed - not confirming")
            return True
        return None

    if "expect_left" in params:
        return None   # already sent: do not recompute the amount, wait for the result by balance

    if kind == OP_RETURN:
        if data.state == STATE_FUNDED:
            # While the money is "in play", the contract will not accept ReturnToCustomer; the surplus is handled after the deal closes
            await skip(op_id, "escrow_funded")
            log(f"operation {op_id} (return): escrow FUNDED - return after the deal closes")
            return True
        amount = int(params.get("amount", 0))
    else:
        if data.state != escrow_ops.RETRY_STATES[RETRY_KIND[kind]]:
            await fail(op_id, f"retry \"{RETRY_LABEL[kind]}\" is impossible: escrow in state {data.state_name}")
            return True
        amount = escrow_ops.retry_amount(data, RETRY_KIND[kind])

    if amount <= 0 or jetton_balance is None or jetton_balance < amount:
        await fail(op_id, f"the USDT wallet holds {jetton_balance}, but {amount} must be sent (min. units)")
        return True
    params.update(amount=amount, expect_left=jetton_balance - amount)
    await update_op(op_id, params=params)
    return None


# ---------------------------------------------------------------------------------------------------------------
# Deposit delivery (relay_deposit)

# Reason the delivery stopped -> message to the customer (None - do not write: the deal was cancelled or already funded)
RELAY_STOP_TEXT = {"stale_signature": "dep.stale", "no_funds": "dep.no_funds", "expired": "dep.expired",
                   "consumed_no_deposit": "dep.failed", "not_awaiting": None}


async def wallet_seqno(client, address: Address) -> int:
    """seqno of the customer's wallet; a wallet not created yet - 0 (as in a Tonkeeper signature for a new wallet)."""
    info = await client.get_info(address)
    if info.state.value != "active":
        return 0
    return int((await client.run_get_method(address, "seqno"))[0])


async def relay_stop(op_id: int, deal_id: str, result: str) -> None:
    """No delivery (or it did not produce a deposit): the operation is closed, a log event, a message to the customer."""
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        op = await db.get(ChainOperation, op_id, with_for_update=True)
        # "spent without a deposit" - something happened on the network, the rest - before sending
        op.status = OP_DONE if result == "consumed_no_deposit" else OP_SKIPPED
        op.result, op.done_at = result, datetime.utcnow()
        customer_id, title = deal.customer_id, deal.title
        if RELAY_STOP_TEXT.get(result):
            system_event(db, deal, "deposit_relay_failed", {"result": result})
        await signal_deal_updated(db, deal.id)
        await db.commit()
    log(f"operation {op_id} (relay_deposit, deal {deal_id}): stopped - {result}")
    key = RELAY_STOP_TEXT.get(result)
    if key and customer_id:
        await send_bot_message(customer_id, Msg(key, title=title), deal_id)


async def check_relay(client, op_id: int, deal_id: str, deal_status: str, data: EscrowData, params: dict,
                      status: str, sent_at: datetime | None) -> bool | None:
    """Before delivery: True - decided here (stopped or waiting), None - deliver. Escrow FUNDED is already handled by is_done."""
    customer = Address(params["wallet"])
    seqno = await wallet_seqno(client, customer)
    signed = int(params["seqno"])
    if status == OP_SENDING and seqno > signed:
        # The wallet already executed the signature but the escrow is not FUNDED: the transfer may still be travelling down the
        # chain - wait RESEND_GRACE
        if sent_at and (datetime.utcnow() - sent_at).total_seconds() < RESEND_GRACE:
            return False
        await relay_stop(op_id, deal_id, "consumed_no_deposit")
        return True
    jetton_wallet = await customer_jetton_wallet(client, platform_addresses()["jetton_minter"], customer)
    balance = await read_jetton_balance(client, jetton_wallet)
    verdict = relay_precheck(deal_status=deal_status, escrow_state=data.state, wallet_seqno=seqno, signed_seqno=signed,
                             jetton_balance=balance, amount=int(params["amount"]), now=int(datetime.utcnow().timestamp()),
                             expires_at=int(params["expires_at"]))
    if verdict:
        await relay_stop(op_id, deal_id, verdict)
        return True
    return None


# ---------------------------------------------------------------------------------------------------------------
# TON for gas to the customer (gas_topup)

def fmt_gram(nano: int) -> str:
    return f"{nano / GRAM:f}".rstrip("0").rstrip(".")


async def topup_finish(op_id: int, deal_id: str, result: str, value: int | None = None) -> None:
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        op = await db.get(ChainOperation, op_id, with_for_update=True)
        op.status, op.result, op.done_at, op.last_error = OP_DONE, result, datetime.utcnow(), None
        if result == "ok" and value:
            system_event(db, deal, "gas_topped_up", {"ton": fmt_gram(value)})
        await signal_deal_updated(db, deal.id)
        await db.commit()
    log(f"operation {op_id} (gas_topup, deal {deal_id}): done - {result}")


async def process_topup(client, wallet, op, deal_status: str, data: EscrowData | None) -> bool:
    op_id, deal_id, kind, params, status, sent_at, attempts = op
    customer = Address(params["wallet"])
    ton = (await client.get_info(customer)).balance
    if status == OP_SENDING:
        # Already sent (failure after sending). TON is never sent again - only check whether it arrived.
        if (data is not None and data.state == STATE_FUNDED) or ton >= TOPUP_NEED:
            await topup_finish(op_id, deal_id, "ok", int(params["value"]))
            return True
        if sent_at and (datetime.utcnow() - sent_at).total_seconds() < RESEND_GRACE:
            return False
        await fail(op_id, "TON for the customer's gas was not confirmed; not sent again (it would be a second gift) - "
                          "check the operator wallet in an explorer")
        return True

    if not DEPOSIT_TOPUP_ENABLED:
        # Disabled while the operation was queued - TON is not sent (SEC-04)
        await skip(op_id, "topup_disabled")
        log(f"operation {op_id} (gas_topup, deal {deal_id}): gas top-up is disabled - not sending")
        return True
    jetton_wallet = await customer_jetton_wallet(client, platform_addresses()["jetton_minter"], customer)
    verdict = topup_precheck(deal_status=deal_status, escrow_state=data.state if data is not None else -1,
                             ton_balance=ton, jetton_balance=await read_jetton_balance(client, jetton_wallet),
                             amount=int(params["amount"]))
    if verdict == "not_needed":
        await topup_finish(op_id, deal_id, "not_needed")   # the wallet has enough TON of its own - the customer will send the transfer
        return True
    if verdict:
        await skip(op_id, verdict)
        log(f"operation {op_id} (gas_topup, deal {deal_id}): not needed - {verdict}")
        return True

    value = int(params["value"])
    if await safety_blocked(op_id, deal_id, kind):
        return False
    try:
        await escrow_ops._check_operator_balance(wallet, value)
    except EscrowOpError as e:
        await fail(op_id, str(e))
        return True
    await update_op(op_id, status=OP_SENDING, attempts=attempts + 1, sent_at=datetime.utcnow())
    log(f"operation {op_id} (gas_topup, deal {deal_id}): sending {fmt_gram(value)} TON for gas")
    try:
        await escrow_ops.send_gas(wallet, customer, value)
    except (EscrowOpError, OperatorSendError) as e:
        log(f"operation {op_id}: not confirmed - {e}")
        await update_op(op_id, last_error=str(e)[:2000])
        return True
    await topup_finish(op_id, deal_id, "ok", value)
    return True


# ---------------------------------------------------------------------------------------------------------------
# Test tUSDT (faucet, testnet only)

FAUCET_WAIT = 60   # sec: how long to wait for crediting after sending before releasing the queue


async def faucet_finish(op_id: int, params: dict) -> None:
    amount = fmt_units(int(params["amount"]))
    await update_op(op_id, status=OP_DONE, result="ok", done_at=datetime.utcnow(), last_error=None)
    log(f"operation {op_id} (faucet): {amount} tUSDT credited")
    if params.get("telegram_id"):
        await send_bot_message(str(params["telegram_id"]), Msg("faucet.done", amount=amount), None)


async def process_faucet(client, wallet, op) -> bool:
    op_id, _, kind, params, status, sent_at, attempts = op
    params = dict(params or {})
    if get_network() != "testnet":
        await fail(op_id, "the tUSDT faucet is testnet only")
        return True
    minter = platform_addresses()["jetton_minter"]
    recipient = Address(params["wallet"])
    amount = int(params["amount"])
    recipient_jw = await customer_jetton_wallet(client, minter, recipient)
    balance = await read_jetton_balance(client, recipient_jw)
    if "expect_min" in params and balance >= int(params["expect_min"]):
        await faucet_finish(op_id, params)
        return True
    if status == OP_SENDING and sent_at and (datetime.utcnow() - sent_at).total_seconds() < RESEND_GRACE:
        return False
    if attempts >= MAX_ATTEMPTS:
        await fail(op_id, f"tUSDT not credited after {attempts} attempts")
        return True
    operator_jw = await customer_jetton_wallet(client, minter, wallet.address)
    stock = await read_jetton_balance(client, operator_jw)
    if stock < amount:
        await fail(op_id, f"the operator's USDT wallet holds {fmt_units(stock)} tUSDT, but {fmt_units(amount)} must be given - "
                          "top up the tUSDT stock on the operator wallet")
        return True
    if await safety_blocked(op_id, None, kind):
        return False
    params.setdefault("expect_min", balance + amount)
    await update_op(op_id, params=params, status=OP_SENDING, attempts=attempts + 1, sent_at=datetime.utcnow())
    log(f"operation {op_id} (faucet): sending {fmt_units(amount)} tUSDT, attempt {attempts + 1}")
    try:
        await escrow_ops.send_jettons(wallet, operator_jw, recipient, amount)
    except (EscrowOpError, OperatorSendError) as e:
        log(f"operation {op_id}: failed - {e}")
        await update_op(op_id, last_error=str(e)[:2000])
        return True
    for _ in range(FAUCET_WAIT // 3):
        await asyncio.sleep(3)
        if await read_jetton_balance(client, recipient_jw) >= int(params["expect_min"]):
            await faucet_finish(op_id, params)
            return True
    return True   # crediting is still in flight - recheck on the next pass


# ---------------------------------------------------------------------------------------------------------------
# One operation

async def send(client, wallet, kind: str, address: Address, params: dict | None, deal_id: str) -> None:
    if kind == OP_DEPLOY:
        async with SessionLocal() as db:
            deal = await load_deal_locked(db, deal_id)
            init = escrow_init_for_deal(deal)
            await db.rollback()
        if escrow_address(init) != address:
            raise EscrowOpError("the address from the deal data does not match the stored escrow_address - deploy stopped")
        await escrow_ops.deploy_escrow(client, wallet, init)
    elif kind == OP_CANCEL:
        await escrow_ops.cancel(client, wallet, address)
    elif kind == OP_RELEASE:
        await escrow_ops.release(client, wallet, address)
    elif kind == OP_REFUND:
        await escrow_ops.refund(client, wallet, address)
    elif kind == OP_EXTEND:
        await escrow_ops.extend_emergency(client, wallet, address, int(params["new_emergency_at"]))
    elif kind == OP_WITHDRAW:
        await escrow_ops.withdraw_ton(client, wallet, address)
    elif kind == OP_CONFIRM:
        await escrow_ops.confirm_deposit(client, wallet, address)
    elif kind == OP_RETURN:
        await escrow_ops.return_to_customer(client, wallet, address, int(params["amount"]), int(params["expect_left"]))
    elif kind in RETRY_OPS:
        await escrow_ops.retry_transfer(client, wallet, address, RETRY_KIND[kind], int(params["expect_left"]))
    elif kind == OP_RELAY:
        customer, body, init = relay_parts(params["internal_boc"])
        if customer != Address(params["wallet"]):
            raise EscrowOpError("the signed message recipient is not the customer wallet from the operation")
        await escrow_ops.relay_deposit(client, wallet, address, customer, body, init, RELAY_VALUE)
    else:
        raise ValueError(f"unknown operation kind {kind}")


async def process(client, wallet, op) -> bool:
    """Return True if something was done (the next one can be taken right away), False - the operation is waiting."""
    op_id, deal_id, kind, params, status, sent_at, attempts = op
    if deal_id is None:
        if kind == OP_FAUCET:
            return await process_faucet(client, wallet, op)
        await fail(op_id, f"operation {kind} without a deal")
        return True
    async with SessionLocal() as db:
        deal = await load_deal_locked(db, deal_id)
        address_raw = deal.escrow_address
        target = deal.emergency_target
        deal_status = deal.status
        deal_units = to_units(deal.amount)
        await db.rollback()
    if not address_raw:
        await fail(op_id, "the deal has no escrow_address")
        return True
    address = Address(address_raw)
    if kind == OP_EXTEND:
        # Take the latest target from the deal; old operations carry the target in params - take it into account too.
        params = {"new_emergency_at": max(target or 0, int((params or {}).get("new_emergency_at", 0)))}

    data = await read_escrow_safe(client, address)
    if kind == OP_TOPUP:
        return await process_topup(client, wallet, op, deal_status, data)
    balance = (await client.get_info(address)).balance if kind == OP_WITHDRAW else None
    jetton_balance = await jetton_balance_of(client, kind, data)

    if kind == OP_EXTEND and data is not None and data.state not in OPEN_STATES:
        # The deal is already closed (payout/refund/cancel happened earlier) - nothing to move, the contract would not allow it
        await finish(op_id, deal_id, kind, data, "escrow_closed")
        log(f"operation {op_id} (extend, deal {deal_id}): the escrow is already closed - not needed")
        return True

    # 1. Already done?
    if is_done(kind, data, params, balance, jetton_balance):
        await finish(op_id, deal_id, kind, data, "ok" if status == OP_SENDING else "already_done", params)
        log(f"operation {op_id} ({kind}, deal {deal_id}): done")
        return True

    # Special cases by escrow state
    if kind == OP_CANCEL and data is not None and data.state == STATE_FUNDED:
        await cancel_lost_race(op_id, deal_id, data)
        log(f"operation {op_id}: the deposit arrived before the cancel -> Refund enqueued")
        return True
    if kind == OP_DEPLOY and data is not None and data.state == STATE_INITIALIZING:
        # The escrow is created, waiting for the minter's answer (TEP-89). Do not repeat the deploy.
        if sent_at and (datetime.utcnow() - sent_at).total_seconds() > DEPLOY_STUCK_AFTER:
            await fail(op_id, "the escrow was created, but the minter did not answer with the USDT wallet address within 10 minutes")
            return True
        return False
    if kind != OP_DEPLOY and data is None:
        if status == OP_SENDING or attempts > 0:
            await fail(op_id, "the escrow is not on the network, although a command for it was already sent")
        else:
            return False  # the deploy is still in flight (operations are ordered, but wait just in case)
        return True

    # Deposit delivery: checks right before sending (the deal may have been cancelled, the wallet may have done another
    # operation)
    if kind == OP_RELAY and data is not None:
        verdict = await check_relay(client, op_id, deal_id, deal_status, data, params or {}, status, sent_at)
        if verdict is not None:
            return verdict

    # Emergency operations: checks right before sending (the state may have changed since enqueueing)
    if kind in (OP_CONFIRM, *BALANCE_OPS) and data is not None:
        verdict = await check_emergency_op(op_id, kind, data, params, jetton_balance)
        if verdict is not None:
            return verdict
        params = (await load_params(op_id)) or params

    # 2. Sent recently - the message may still be in flight
    if status == OP_SENDING and sent_at and (datetime.utcnow() - sent_at).total_seconds() < RESEND_GRACE:
        return False
    if attempts >= MAX_ATTEMPTS:
        await fail(op_id, f"no result after {attempts} attempts")
        return True

    # SEC-02: pause and circuit breaker - right before sending. The payout/refund amount is stored in params.usdt
    # (the circuit breaker uses it to count how many USDT left escrows within the hour and the day).
    extra = {}
    # Payout review (trust.py): before the FIRST payout send to the executor - suspicion signals.
    # If any - the payout waits for a dispatcher or owner to confirm in Control (an already sent one is not held:
    # its result only needs to be checked against the escrow).
    if kind == OP_RELEASE and attempts == 0 and (params or {}).get("review") != "approved":
        await aml_payout_check(op_id, deal_id)
        if await review_hold(op_id, deal_id):
            return False
    if kind in safety.PAUSE_OPS:
        units = 0
        if kind in safety.USDT_OUT_OPS:
            units = deal_units if kind in (OP_RELEASE, OP_REFUND) else int((params or {}).get("amount", 0))
            params = {**(params or {}), "usdt": units}
            extra["params"] = params
        if await safety_blocked(op_id, deal_id, kind, units):
            return False

    # 3. Mark "sending" BEFORE sending
    await update_op(op_id, status=OP_SENDING, attempts=attempts + 1, sent_at=datetime.utcnow(), **extra)
    log(f"operation {op_id} ({kind}, deal {deal_id}): sending, attempt {attempts + 1}")

    # 4. Send and wait
    try:
        await send(client, wallet, kind, address, params, deal_id)
    except (EscrowOpError, OperatorSendError) as e:
        log(f"operation {op_id}: failed - {e}")
        await update_op(op_id, last_error=str(e)[:2000])
        return True  # recheck after RESEND_GRACE (reading the escrow first)

    # 5. Reread and complete
    data = await read_escrow_safe(client, address)
    balance = (await client.get_info(address)).balance if kind == OP_WITHDRAW else None
    jetton_balance = await jetton_balance_of(client, kind, data)
    if is_done(kind, data, params, balance, jetton_balance):
        await finish(op_id, deal_id, kind, data, "ok", params)
        log(f"operation {op_id} ({kind}): done")
    return True


# ---------------------------------------------------------------------------------------------------------------

async def main() -> None:
    check_startup("WORKER")
    if not CHAIN_ENABLED:
        log(f"CHAIN_MODE={CHAIN_MODE}: blockchain is off, the worker has nothing to do - only \"I am alive\" marks")
        while True:
            await heartbeat.beat(SessionLocal, "worker")
            await asyncio.sleep(60)

    async with make_toncenter_client() as client:
        wallet = load_operator_wallet(client)
        expected = platform_addresses()["operator"]
        if wallet.address != expected:
            raise SystemExit("the key in .env.operator is not for the OPERATOR_ADDRESS wallet - worker stopped")
        await wallet.refresh()
        log(f"started: network {get_network()}, operator {wallet.address.to_str(is_bounceable=False, is_test_only=True)}, "
            f"balance {wallet.balance / GRAM:.4f} GRAM")

        while True:
            await heartbeat.beat(SessionLocal, "worker")   # OPS-04: "I am alive" mark (at most once every 30 sec)
            try:
                op = await next_operation()
                worked = await process(client, wallet, op) if op else False
            except Exception:
                log("loop error:\n" + traceback.format_exc())
                worked = False
            if not worked:
                await asyncio.sleep(IDLE_SLEEP)


if __name__ == "__main__":
    asyncio.run(main())

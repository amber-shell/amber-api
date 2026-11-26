"""Link "deal in the database <-> escrow on the blockchain" for the web API. There is no key here and there must not be.

The web API (main.py) uses this module to:
    - on "Accept response" compute the escrow initial data and address and store them in the deal;
    - enqueue an operation for the worker (`enqueue`) IN THE SAME DB transaction as the status change.
The worker (app/worker.py) builds the same initial data from the deal with the same function and checks the address
before deploying.
"""
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ton_core import Address

from app.chain import testnet
from app.chain.config import platform_addresses
from app.chain.escrow_contract import (
    ESCROW_VERSION,
    MAX_EMERGENCY_EXTENSION,
    V2,
    V3,
    EscrowInit,
    deal_id_from_uuid,
    escrow_address,
    terms_hash_from_hex,
)
from app.deal_state import DEPOSIT_GRACE, DEPOSIT_TTL
from app.models import ChainOperation, Deal
from app.money import deal_money

DAY = 86400
EMERGENCY_EXTRA_DAYS = 30  # emergency deadline = the latest deal deadline + 30 days

# Operation kinds
OP_DEPLOY = "deploy"
OP_CANCEL = "cancel"
OP_RELEASE = "release"
OP_REFUND = "refund"
OP_EXTEND = "extend_emergency"
OP_WITHDRAW = "withdraw_ton"
# Emergency operations of the watcher and owner buttons in Control
OP_CONFIRM = "confirm_deposit"        # deposit without a notification, exactly the required amount -> ConfirmDeposit
OP_RETURN = "return_to_customer"      # params: amount (min. units) -> ReturnToCustomer, money to the customer only
OP_RETRY_PAYOUT = "retry_payout"      # RetryTransfer{1}: retry the payout to the executor
OP_RETRY_FEE = "retry_fee"            # RetryTransfer{2}: retry the fee
OP_RETRY_REFUND = "retry_refund"      # RetryTransfer{3}: retry the refund to the customer
RETRY_OPS = (OP_RETRY_PAYOUT, OP_RETRY_FEE, OP_RETRY_REFUND)
# Deliver a deposit signed by the customer's wallet (signMessage) and pay the gas.
# params: internal_boc (signed message), wallet (raw customer wallet address), seqno, expires_at, amount.
OP_RELAY = "relay_deposit"
# Wallet without SignMessage: the operator sends TON for gas, the customer sends the transfer (off by default).
# params: wallet (raw customer wallet address), value (nano-TON), amount (deal amount, min. USDT units).
OP_TOPUP = "gas_topup"
# Dev environment on testnet only: transfer of test tUSDT from the operator wallet.
# Operation WITHOUT a deal (deal_id = NULL). params: telegram_id, wallet (raw), amount (min. units).
OP_FAUCET = "faucet"
# Control does not retry these operations with a button: a retry would send TON/tUSDT a second time or a stale signature
NO_RETRY_OPS = (OP_RELAY, OP_TOPUP, OP_FAUCET)
# Operations whose result is visible in the escrow USDT wallet balance (params.expect_left is computed by the worker
# before sending)
BALANCE_OPS = (OP_RETURN, *RETRY_OPS)

# Operation statuses
OP_PENDING = "pending"
OP_SENDING = "sending"
OP_DONE = "done"
OP_FAILED = "failed"
OP_SKIPPED = "skipped"   # no longer needed (e.g. the deploy was cancelled before it was sent)
OP_ACTIVE = (OP_PENDING, OP_SENDING)


class DealEscrowError(ValueError):
    """An escrow cannot be built from the deal data (missing or invalid wallet address, etc.)."""


def parse_wallet(value: str | None, who: str) -> Address:
    if not value:
        raise DealEscrowError(f"{who}_wallet_required")
    try:
        return Address(value)
    except Exception:
        raise DealEscrowError(f"{who}_wallet_invalid") from None


def dev_wallet_fallback(role: str) -> str:
    """Only ENV=dev and REQUIRE_WALLETS=0: test testnet addresses instead of the user's
    wallet. Customer = deployer (holds tUSDT - the deposit is made with an Acton script), executor = executor."""
    addr = testnet.DEPLOYER if role == "customer" else testnet.EXECUTOR
    return addr.to_str(is_user_friendly=True, is_url_safe=True, is_bounceable=True, is_test_only=True)


# Deposit window: the work deadline counts from "Funded", which may happen up to 12 h 15 min after the deploy
DEPOSIT_WINDOW = int((DEPOSIT_TTL + DEPOSIT_GRACE).total_seconds())


def initial_emergency_at(work_days: int, now: float | None = None) -> int:
    """Emergency deadline at deploy: now + deposit window + work days + 30 days.

    The deposit window is included because otherwise a deposit at the end of the 12-hour window would give a work
    deadline leaving less than 30 days before the emergency deadline (emergency deadline invariant), and every such deal
    would need ExtendEmergency."""
    return int(now if now is not None else time.time()) + DEPOSIT_WINDOW + (work_days + EMERGENCY_EXTRA_DAYS) * DAY


def unix(dt: datetime) -> int:
    """naive UTC from the database -> unix time."""
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def emergency_needed(deadline: datetime) -> int:
    """Emergency deadline needed to protect the active deal deadline: deadline + 30 days."""
    return unix(deadline) + EMERGENCY_EXTRA_DAYS * DAY


def deal_escrow_version(deal: Deal) -> str:
    """Escrow code version of the deal. NULL - escrow created before v3.3, always 0.2.0."""
    return deal.escrow_version or V2


def escrow_init_for_deal(deal: Deal) -> EscrowInit:
    """Escrow initial data from the deal (for its version). Requires customer_wallet, executor_wallet, emergency_at.

    v3: the fee is the exact amount from the deal (deal_money: both for "fee on top" and for old "fee from the amount"
    deals - then a v3 escrow repeats the old calculation), the emergency deadline cap in the initial data is 0 (the
    contract sets it itself).
    v2: fee_bps percentage, as before (needed so the worker can verify the address of already created v2 escrows)."""
    if deal.emergency_at is None:
        raise DealEscrowError("emergency_at_missing")
    platform = platform_addresses()
    version = deal_escrow_version(deal)
    deposit, fee, _ = deal_money(deal)
    money = {"fee": fee} if version == V3 else {"fee_bps": deal.fee_bps}
    return EscrowInit(
        deal_id=deal_id_from_uuid(deal.id),
        emergency_at=deal.emergency_at,
        amount=deposit,
        terms_hash=terms_hash_from_hex(deal.terms_hash),
        customer=parse_wallet(deal.customer_wallet, "customer"),
        executor=parse_wallet(deal.executor_wallet, "executor"),
        fee_wallet=platform["fee_wallet"],
        operator=platform["operator"],
        arbiter=platform["arbiter"],
        jetton_minter=platform["jetton_minter"],
        version=version,
        **money,
    )


def prepare_escrow(deal: Deal, now: float | None = None) -> str:
    """On "Accept response": choose the escrow version (new ones - current, v3), fix the emergency deadline and its cap,
    compute the escrow address. Returns the raw address."""
    deal.escrow_version = ESCROW_VERSION
    deal.emergency_at = initial_emergency_at(deal.work_days, now)
    # (v3, SEC-14) the same cap the contract sets in InitEscrow: original deadline + one year
    deal.emergency_cap = deal.emergency_at + MAX_EMERGENCY_EXTENSION if ESCROW_VERSION == V3 else None
    init = escrow_init_for_deal(deal)
    init.check_deployable()
    deal.escrow_address = escrow_address(init).to_str(is_user_friendly=False)
    return deal.escrow_address


def enqueue(db: AsyncSession, deal_id: str, kind: str, params: dict | None = None) -> ChainOperation:
    """Enqueue an operation. The caller commits - together with the deal status change."""
    op = ChainOperation(deal_id=deal_id, kind=kind, params=params, status=OP_PENDING)
    db.add(op)
    return op


async def has_active(db: AsyncSession, deal_id: str, kind: str) -> bool:
    """Whether the deal has an unfinished operation of this kind (the unique index prevents a second one)."""
    row = (await db.execute(
        select(ChainOperation.id).where(ChainOperation.deal_id == deal_id, ChainOperation.kind == kind,
                                        ChainOperation.status.in_(OP_ACTIVE))
    )).first()
    return row is not None


async def enqueue_once(db: AsyncSession, deal_id: str, kind: str, params: dict | None = None) -> ChainOperation | None:
    """Enqueue an operation if no unfinished one of the same kind exists. None - already queued."""
    if await has_active(db, deal_id, kind):
        return None
    return enqueue(db, deal_id, kind, params)


async def enqueue_cancel(db: AsyncSession, deal_id: str) -> str:
    """Cancel a deal that has (or will have) an escrow.

    If the deploy has not started sending yet - just skip it (no escrow appears, no gas spent).
    Otherwise enqueue Cancel: the worker runs it after the deploy (operations run in id order).
    Returns what was done: 'deploy_skipped' or 'cancel_enqueued'.
    """
    pending_deploy = (await db.execute(
        select(ChainOperation)
        .where(ChainOperation.deal_id == deal_id, ChainOperation.kind == OP_DEPLOY,
               ChainOperation.status == OP_PENDING)
        .with_for_update()
    )).scalar_one_or_none()
    if pending_deploy is not None:
        pending_deploy.status = OP_SKIPPED
        pending_deploy.result = "cancelled_before_send"
        return "deploy_skipped"
    enqueue(db, deal_id, OP_CANCEL)
    return "cancel_enqueued"


async def ensure_emergency(db: AsyncSession, deal: Deal, deadline: datetime) -> bool:
    """Emergency deadline invariant: the escrow must "hold out" until deadline + 30 days.

    Target emergency deadline: raise deal.emergency_target, and if there is no unfinished extend_emergency operation -
    enqueue one. If there is one, a new one is not needed: at send time the worker takes the latest target, and if the
    target grew after sending - it enqueues the next one itself after completion. Returns True if the target grew.
    Call only for deals with an escrow (CHAIN_ENABLED and escrow_address); the caller commits.
    """
    needed = emergency_needed(deadline)
    # (v3, SEC-14) the escrow will not move the deadline above the cap - do not raise the target above it, and alert the
    # owner: the deal must be closed (resolve the dispute, approve or refund) before the cap, otherwise the emergency exit
    # fires after it
    if deal.emergency_cap and needed > deal.emergency_cap:
        from app.incidents import raise_incident
        await raise_incident(db, "emergency_cap_reached", deal.id, {
            "deal_deadline": deadline.strftime("%d.%m.%Y %H:%M UTC"), "needed": needed, "emergency_cap": deal.emergency_cap,
            "emergency_cap_human": datetime.fromtimestamp(deal.emergency_cap, tz=timezone.utc)
            .strftime("%d.%m.%Y %H:%M UTC")})
        needed = deal.emergency_cap
    current = max(deal.emergency_target or 0, deal.emergency_at or 0)
    if needed <= current:
        return False
    deal.emergency_target = needed
    active = (await db.execute(
        select(ChainOperation.id)
        .where(ChainOperation.deal_id == deal.id, ChainOperation.kind == OP_EXTEND,
               ChainOperation.status.in_(OP_ACTIVE))
    )).first()
    if active is None:
        enqueue(db, deal.id, OP_EXTEND)
    return True

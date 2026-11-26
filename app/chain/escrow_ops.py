"""Operator actions on an escrow: deploy, Cancel, Release, Refund, ExtendEmergency, WithdrawTon.

Each action:
    1) reads the escrow and checks that the action is allowed (state, that we are this escrow's operator, gas
       balance) - the contract checks anyway, but a rejected command costs gas and confuses the log;
    2) sends one message from the operator wallet and waits until the wallet accepts it (seqno grew);
    3) waits until the escrow actually changes state (get-method read), and only then returns the result.

Called by the operator worker for operations from `chain_operations`. Idempotency
(not sending twice after a failure) is the job of the worker and the queue, not this module: one attempt here,
an honest error.

Gas amounts - as in the verified Acton scripts (scripts/utils/common.tolk). Unspent gas stays on the escrow
and is returned to the operator with WithdrawTon after the deal is closed.
"""
import asyncio
import time

from ton_core import Address

from app.chain.escrow_contract import (
    EscrowInit,
    build_state_init,
    RETRY_FEE,
    RETRY_PAYOUT,
    RETRY_REFUND,
    cancel_body,
    confirm_deposit_body,
    escrow_address,
    extend_emergency_body,
    init_escrow_body,
    refund_body,
    release_body,
    retry_transfer_body,
    return_to_customer_body,
    withdraw_ton_body,
)
from app.chain.escrow_reader import (
    STATE_AWAITING_DEPOSIT,
    STATE_CANCELLED,
    STATE_FUNDED,
    STATE_INITIALIZING,
    STATE_REFUNDED,
    STATE_RELEASED,
    EscrowData,
    read_escrow,
    read_jetton_balance,
)
from app.chain.operator_wallet import GRAM, send_and_confirm

DEPLOY_VALUE = 3 * GRAM // 10    # 0.3: minter request 0.05 + emergency refund reserve 0.15 + gas (the contract requires >= 0.22)
RELEASE_VALUE = 3 * GRAM // 10   # 0.3: two jetton transfers (the contract requires >= 0.22)
REFUND_VALUE = 3 * GRAM // 10    # 0.3: one jetton transfer (the contract requires >= 0.12)
SMALL_VALUE = GRAM // 20         # 0.05: Cancel / ExtendEmergency / WithdrawTon / ConfirmDeposit - processing gas only
TRANSFER_CMD_VALUE = 2 * GRAM // 10  # 0.2: ReturnToCustomer / RetryTransfer - one jetton transfer (the contract requires >= 0.12)

STATE_TIMEOUT = 120              # sec: how long to wait for the escrow to change state (the deploy also waits for the minter's answer)
MIN_OPERATOR_RESERVE = GRAM // 20  # at least 0.05 must stay on the operator wallet after sending, for fees


class EscrowOpError(Exception):
    """The action is not allowed or was not confirmed."""


def new_query_id() -> int:
    """queryId of the command. Later - the chain_operations id (links the transaction to the log)."""
    return int(time.time() * 1000) & ((1 << 64) - 1)


async def _check_operator_balance(wallet, value: int) -> None:
    await wallet.refresh()
    if wallet.balance < value + MIN_OPERATOR_RESERVE:
        raise EscrowOpError(
            f"the operator wallet has {wallet.balance / GRAM:.4f} GRAM, at least {(value + MIN_OPERATOR_RESERVE) / GRAM:.2f} is needed"
        )


def _check_we_are_operator(data: EscrowData, wallet) -> None:
    if data.operator != wallet.address:
        raise EscrowOpError("this escrow's operator is another wallet: it will reject our commands (401 NotOperator)")


async def _account_state(client, address: Address) -> str:
    return (await client.get_info(address)).state.value


async def _wait_for(client, address: Address, done, what: str, timeout: float = STATE_TIMEOUT) -> EscrowData:
    """Wait until done(escrow data) is true. Read errors while waiting (escrow not created yet) are tolerated."""
    started = time.monotonic()
    last_error = None
    while time.monotonic() - started < timeout:
        await asyncio.sleep(3)
        try:
            data = await read_escrow(client, address)
        except Exception as e:  # noqa: BLE001 - the get-method fails before the deploy, this is expected
            last_error = e
            continue
        if done(data):
            return data
    raise EscrowOpError(f"gave up waiting after {timeout:.0f} sec: {what} (last read error: {last_error})")


async def deploy_escrow(client, wallet, init: EscrowInit) -> tuple[Address, EscrowData]:
    """Deploy the escrow (StateInit + InitEscrow) and wait for AWAITING_DEPOSIT - the minter answered with the USDT wallet address."""
    init.check_deployable()
    if init.operator != wallet.address:
        raise EscrowOpError("the operator in the initial data is not our wallet: the escrow would not obey our commands")
    address = escrow_address(init)
    state = await _account_state(client, address)
    if state == "active":
        raise EscrowOpError(f"escrow {address.to_str()} is already deployed (use another dealId)")
    await _check_operator_balance(wallet, DEPLOY_VALUE)

    await send_and_confirm(
        wallet, address, DEPLOY_VALUE,
        body=init_escrow_body(new_query_id()),
        state_init=build_state_init(init),
        bounce=False,  # like sendDeployAndInit: the contract does not exist yet, no bounce needed
    )
    data = await _wait_for(
        client, address, lambda d: d.state != STATE_INITIALIZING,
        "escrow created and the minter answered with the USDT wallet address (AWAITING_DEPOSIT)",
    )
    if data.state != STATE_AWAITING_DEPOSIT:
        raise EscrowOpError(f"unexpected state after deploy: {data.state_name}")
    return address, data


async def _command(client, wallet, address: Address, allowed: set[int], value: int, body, done, what: str) -> EscrowData:
    data = await read_escrow(client, address)
    _check_we_are_operator(data, wallet)
    if data.state not in allowed:
        raise EscrowOpError(f"escrow in state {data.state_name} - the command is not allowed here")
    await _check_operator_balance(wallet, value)
    await send_and_confirm(wallet, address, value, body=body, bounce=True)  # an escrow rejection returns the GRAM to the operator
    return await _wait_for(client, address, done, what)


async def cancel(client, wallet, address: Address) -> EscrowData:
    """Cancellation before the deposit. If the deposit arrived first - the escrow is FUNDED, the cancel is rejected -> Refund needed."""
    return await _command(
        client, wallet, address, {STATE_INITIALIZING, STATE_AWAITING_DEPOSIT}, SMALL_VALUE,
        cancel_body(new_query_id()), lambda d: d.state != STATE_AWAITING_DEPOSIT and d.state != STATE_INITIALIZING,
        "escrow cancelled (CANCELLED)",
    )


async def release(client, wallet, address: Address) -> EscrowData:
    """Payout to the executor (amount - fee) and the fee. Only from FUNDED."""
    return await _command(
        client, wallet, address, {STATE_FUNDED}, RELEASE_VALUE,
        release_body(new_query_id()), lambda d: d.state != STATE_FUNDED, "payout (RELEASED)",
    )


async def refund(client, wallet, address: Address) -> EscrowData:
    """Full refund to the customer. Only from FUNDED."""
    return await _command(
        client, wallet, address, {STATE_FUNDED}, REFUND_VALUE,
        refund_body(new_query_id()), lambda d: d.state != STATE_FUNDED, "refund (REFUNDED)",
    )


async def extend_emergency(client, wallet, address: Address, new_emergency_at: int) -> EscrowData:
    """Move the emergency deadline forward (the backend must do this on submit, revision, dispute, extension)."""
    data = await read_escrow(client, address)
    if new_emergency_at <= data.emergency_at:
        raise EscrowOpError("the emergency deadline can only be moved forward")
    return await _command(
        client, wallet, address, {STATE_INITIALIZING, STATE_AWAITING_DEPOSIT, STATE_FUNDED}, SMALL_VALUE,
        extend_emergency_body(new_query_id(), new_emergency_at),
        lambda d: d.emergency_at == new_emergency_at, "emergency deadline moved",
    )


async def withdraw_ton(client, wallet, address: Address) -> tuple[int, int]:
    """Withdraw the remaining GRAM of a closed deal. Returns (escrow balance before, after) in nano-GRAM."""
    data = await read_escrow(client, address)
    _check_we_are_operator(data, wallet)
    if data.state not in {STATE_RELEASED, STATE_REFUNDED, STATE_CANCELLED}:
        raise EscrowOpError(f"escrow in state {data.state_name} - the remainder can be withdrawn only after closing")
    before = (await client.get_info(address)).balance
    await _check_operator_balance(wallet, SMALL_VALUE)
    await send_and_confirm(wallet, address, SMALL_VALUE, body=withdraw_ton_body(new_query_id()), bounce=True)
    # The escrow state does not change - wait for the balance to drop
    started = time.monotonic()
    while time.monotonic() - started < STATE_TIMEOUT:
        await asyncio.sleep(3)
        after = (await client.get_info(address)).balance
        if after < before:
            return before, after
    raise EscrowOpError("the escrow balance did not decrease in time")


# ---------------------------------------------------------------------------------------------------------------
# Watcher emergency commands. The result of a jetton transfer is visible not in the escrow state but in its
# USDT wallet balance: wait until the balance drops to expect_left (computed by the worker BEFORE the first send).

async def _wait_jetton_balance(client, jetton_wallet: Address, expect_left: int, what: str) -> int:
    started = time.monotonic()
    last = None
    while time.monotonic() - started < STATE_TIMEOUT:
        await asyncio.sleep(3)
        try:
            last = await read_jetton_balance(client, jetton_wallet)
        except Exception:  # noqa: BLE001 - transient read errors are tolerated until the wait ends
            continue
        if last <= expect_left:
            return last
    raise EscrowOpError(f"gave up waiting after {STATE_TIMEOUT} sec: {what} (wallet balance {last}, expected <= {expect_left})")


async def confirm_deposit(client, wallet, address: Address) -> EscrowData:
    """"Silent" deposit: exactly the required amount in the USDT wallet, but no notification -> AWAITING -> FUNDED.
    The caller (worker) checks the amount right before sending; a false confirmation creates no money -
    a payout from an empty wallet does not go through (contract test)."""
    return await _command(
        client, wallet, address, {STATE_AWAITING_DEPOSIT}, SMALL_VALUE,
        confirm_deposit_body(new_query_id()), lambda d: d.state != STATE_AWAITING_DEPOSIT, "deposit confirmed (FUNDED)",
    )


async def return_to_customer(client, wallet, address: Address, amount: int, expect_left: int) -> int:
    """Send amount from the escrow USDT wallet to the customer (the contract allows nobody else). Outside FUNDED."""
    data = await read_escrow(client, address)
    _check_we_are_operator(data, wallet)
    if data.state == STATE_FUNDED or data.jetton_wallet is None:
        raise EscrowOpError(f"escrow in state {data.state_name} - ReturnToCustomer is not allowed here")
    await _check_operator_balance(wallet, TRANSFER_CMD_VALUE)
    await send_and_confirm(wallet, address, TRANSFER_CMD_VALUE,
                           body=return_to_customer_body(new_query_id(), amount), bounce=True)
    return await _wait_jetton_balance(client, data.jetton_wallet, expect_left, f"{amount} went to the customer")


RETRY_STATES = {RETRY_PAYOUT: STATE_RELEASED, RETRY_FEE: STATE_RELEASED, RETRY_REFUND: STATE_REFUNDED}


async def retry_transfer(client, wallet, address: Address, kind: int, expect_left: int) -> int:
    """Retry a transfer (1 payout, 2 fee, 3 refund): the contract sets the recipient and amount, not us."""
    data = await read_escrow(client, address)
    _check_we_are_operator(data, wallet)
    if data.state != RETRY_STATES[kind]:
        raise EscrowOpError(f"escrow in state {data.state_name} - retrying transfer {kind} is not allowed")
    await _check_operator_balance(wallet, TRANSFER_CMD_VALUE)
    await send_and_confirm(wallet, address, TRANSFER_CMD_VALUE,
                           body=retry_transfer_body(new_query_id(), kind), bounce=True)
    return await _wait_jetton_balance(client, data.jetton_wallet, expect_left, f"retry of transfer {kind}")


def retry_amount(data: EscrowData, kind: int) -> int:
    """How much RetryTransfer will send - amounts are taken from the escrow itself (get_escrow_data returns payout and fee)."""
    return {RETRY_PAYOUT: data.payout_amount, RETRY_FEE: data.fee_amount, RETRY_REFUND: data.amount}[kind]


# ---------------------------------------------------------------------------------------------------------------
# Deposit delivery. A transfer signed by the customer's wallet (W5 internal_signed) is delivered to that same
# wallet from the operator wallet with TON attached; the wallet checks the signature and sends the USDT to the escrow
# itself. The customer's money never passes through the operator: the operator only delivers the message and pays gas.

FAUCET_GAS = GRAM // 10          # 0.1 TON attached to a tUSDT transfer from the operator wallet (the change returns to the operator)


async def send_gas(wallet, destination: Address, value: int) -> None:
    """Send TON for gas to the customer's wallet (gas_topup). Non-bounceable: the wallet may not exist yet -
    the TON is credited to its address anyway. Done when the operator wallet has sent the message (seqno grew)."""
    await _check_operator_balance(wallet, value)
    await send_and_confirm(wallet, destination, value, bounce=False)


async def send_jettons(wallet, operator_jetton_wallet: Address, recipient: Address, amount: int) -> None:
    """testnet only: transfer tUSDT from the operator's USDT wallet to the recipient. No notification to the recipient
    (forward_ton = 0): the wallet may not exist yet, and wallets show the token balance anyway."""
    from app.deposit import jetton_transfer_body
    await _check_operator_balance(wallet, FAUCET_GAS)
    body = jetton_transfer_body(amount, recipient, wallet.address, new_query_id(), forward_ton=0)
    await send_and_confirm(wallet, operator_jetton_wallet, FAUCET_GAS, body=body, bounce=True)


async def relay_deposit(client, wallet, escrow: Address, customer_wallet: Address, body, init, value: int) -> EscrowData:
    """Deliver the signed deposit and wait until the escrow becomes FUNDED.

    init - stateInit of the customer's wallet if it does not exist yet (created on receipt).

    ALWAYS bounceable (SEC-04). W5 code (ton-blockchain/wallet-contract-v5, wallet_v5.fc): for an internal
    signed request, a wrong seqno or an expired deadline after the signature check throws. If the customer makes
    another operation in the wallet between our check and the delivery, the signature becomes stale: with bounce the TON
    returns to the operator (minus gas), without bounce it would stay with the customer.
    A wallet that does not exist yet is still created with bounce: per docs.ton.org/foundations/status a message with a
    valid state_init and enough value deploys the contract before processing; bounce fires only on error."""
    data = await read_escrow(client, escrow)
    if data.state != STATE_AWAITING_DEPOSIT:
        raise EscrowOpError(f"escrow in state {data.state_name} - not awaiting a deposit")
    await _check_operator_balance(wallet, value)
    await send_and_confirm(wallet, customer_wallet, value, body=body, state_init=init, bounce=True)
    return await _wait_for(client, escrow, lambda d: d.state != STATE_AWAITING_DEPOSIT, "the deposit reached the escrow (FUNDED)")

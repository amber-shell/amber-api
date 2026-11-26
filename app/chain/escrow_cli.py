"""Dev command: the operator deploys test escrows and commands them on testnet - by hand, one action at a time.

Run (PowerShell, from the repository root; needs the operator service - it reads .env.operator):
    docker compose run --rm operator python -m app.chain.escrow_cli deploy 5          # escrow of deal 5 (dealId = 5)
    docker compose run --rm operator python -m app.chain.escrow_cli cancel  <address>
    docker compose run --rm operator python -m app.chain.escrow_cli release <address>
    docker compose run --rm operator python -m app.chain.escrow_cli refund  <address>
    docker compose run --rm operator python -m app.chain.escrow_cli extend  <address> <days>   # move the emergency deadline
    docker compose run --rm operator python -m app.chain.escrow_cli withdraw <address>
    docker compose run --rm operator python -m app.chain.escrow_cli info <address>

Test deal: customer deployer, executor executor, fee fee-wallet, arbiter arbiter, tUSDT minter,
operator - our wallet; 900 tUSDT, 1 %, test terms fingerprint; emergency deadline = now + (7 + 30) days.
The customer makes the deposit (Acton, their key): acton script --net testnet scripts/deposit.tolk <address>.
testnet only.
"""
import asyncio
import sys
import time

from ton_core import Address

from app.chain import check_escrows, testnet
from app.chain.client import get_network, make_toncenter_client
from app.chain.escrow_contract import EscrowInit, escrow_address
from app.chain.escrow_ops import (
    EscrowOpError,
    cancel,
    deploy_escrow,
    extend_emergency,
    refund,
    release,
    withdraw_ton,
)
from app.chain.escrow_reader import read_escrow
from app.chain.operator_wallet import GRAM, OperatorSendError, load_operator_wallet

TEST_WORK_DAYS = 7
EMERGENCY_EXTRA_DAYS = 30  # emergency deadline = work days + 30 days
DAY = 86400


def kq(addr: Address) -> str:
    return addr.to_str(is_user_friendly=True, is_url_safe=True, is_bounceable=True, is_test_only=True)


def test_deal_init(deal_number: int, operator: Address) -> EscrowInit:
    # Current-version escrow (v3): the fee is an exact amount, the same 1 % of the test amount that fee_bps used to give
    return EscrowInit(
        deal_id=deal_number,
        fee=testnet.TEST_AMOUNT * testnet.TEST_FEE_BPS // 10_000,
        emergency_at=int(time.time()) + (TEST_WORK_DAYS + EMERGENCY_EXTRA_DAYS) * DAY,
        amount=testnet.TEST_AMOUNT,
        terms_hash=testnet.TEST_TERMS_HASH,
        customer=testnet.DEPLOYER,
        executor=testnet.EXECUTOR,
        fee_wallet=testnet.FEE_WALLET,
        operator=operator,
        arbiter=testnet.ARBITER,
        jetton_minter=testnet.TUSDT_MINTER,
    )


async def run(cmd: str, args: list[str]) -> int:
    if get_network() != "testnet":
        print("escrow_cli works on testnet only.")
        return 2
    if cmd == "info":
        return await check_escrows.main(args)

    async with make_toncenter_client() as client:
        wallet = load_operator_wallet(client)
        started = time.monotonic()

        if cmd == "deploy":
            init = test_deal_init(int(args[0]), wallet.address)
            print(f"Deal {args[0]}: escrow address computed in advance: {kq(escrow_address(init))}")
            print(f"Sending deploy + InitEscrow (0.3 GRAM) from operator {kq(wallet.address)} ...")
            address, data = await deploy_escrow(client, wallet, init)
            print(f"Done in {time.monotonic() - started:.0f} sec: {data.state_name}")
            print(f"Escrow address: {kq(address)}")
            return 0

        address = Address(args[0])
        if cmd == "cancel":
            data = await cancel(client, wallet, address)
        elif cmd == "release":
            data = await release(client, wallet, address)
        elif cmd == "refund":
            data = await refund(client, wallet, address)
        elif cmd == "extend":
            current = await read_escrow(client, address)
            new_at = current.emergency_at + int(args[1]) * DAY
            print(f"Emergency deadline: {check_escrows.fmt_time(current.emergency_at)} -> {check_escrows.fmt_time(new_at)}")
            data = await extend_emergency(client, wallet, address, new_at)
        elif cmd == "withdraw":
            before, after = await withdraw_ton(client, wallet, address)
            print(f"Done in {time.monotonic() - started:.0f} sec: the escrow had {before / GRAM:.4f} GRAM, "
                  f"{after / GRAM:.4f} GRAM left; the rest went to the operator")
            return 0
        else:
            raise AssertionError(cmd)
        print(f"Done in {time.monotonic() - started:.0f} sec: {data.state_name}, "
              f"failed transfer flags: {data.failed_transfers}")
        return 0


ARGS = {"deploy": 1, "cancel": 1, "release": 1, "refund": 1, "extend": 2, "withdraw": 1, "info": 1}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ARGS or len(sys.argv) - 2 != ARGS[sys.argv[1]]:
        print(__doc__)
        sys.exit(2)
    try:
        sys.exit(asyncio.run(run(sys.argv[1], sys.argv[2:])))
    except (EscrowOpError, OperatorSendError) as e:
        print(f"REFUSED: {e}")
        sys.exit(1)

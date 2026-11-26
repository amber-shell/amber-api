"""Operator wallet: the platform's hot key that pays gas and signs commands to escrows.

An escrow obeys only the operator and the arbiter, but can send USDT only to the executor, the customer or the fee
wallet - stealing this key does not allow withdrawing clients' money. The wallet holds only GRAM for gas.

Mnemonic (24 words) = ownership of the wallet. Rules:
    - never print it or write it to logs / error texts;
    - testnet: file .env.operator (in .gitignore and .dockerignore), variable OPERATOR_MNEMONIC;
      only the `operator` service in docker-compose gets it, the web backend does not;
    - mainnet: secrets storage only, a small GRAM reserve, an alert on low balance.

Wallet - WalletV5R1 (tonutils 2.5.1). The W5 address depends on the network (network global id is in subwallet_id):
one mnemonic gives different addresses on testnet and mainnet; tonutils takes the network from the client
(verified in the code).

Commands (PowerShell, from the repository root):
    docker compose run --rm -v "${PWD}:/app" backend python -m app.chain.operator_wallet create
        - create a wallet: the mnemonic is written straight to ./.env.operator (not to the screen); an existing file
          is NOT overwritten
    docker compose run --rm operator python -m app.chain.operator_wallet info
        - address, state, balance, seqno
    docker compose run --rm operator python -m app.chain.operator_wallet send-test
        - test transfer of 0.01 GRAM to deployer (testnet only); waits until seqno grows
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ton_core import Address, Cell, MnemonicType, StateInit
from tonutils.contracts import WalletV5R1

from app.chain.client import get_network, make_toncenter_client
from app.chain.testnet import DEPLOYER

ENV_FILE = Path(os.getenv("OPERATOR_ENV_FILE", "/app/.env.operator"))
GRAM = 1_000_000_000  # 1 GRAM = 10^9 nano

# Test transfer: testnet only, a tiny amount, the recipient is our test deployer
TEST_RECIPIENT = DEPLOYER.to_str(is_user_friendly=True, is_bounceable=True, is_test_only=True)
TEST_AMOUNT = GRAM // 100  # 0.01 GRAM
CONFIRM_TIMEOUT = 90       # sec: how long to wait for the network to process the transfer


class OperatorSendError(Exception):
    """The operator transaction was not confirmed (seqno did not grow in time)."""


async def send_and_confirm(
    wallet: WalletV5R1,
    destination: Address,
    amount: int,
    body: Cell | str | None = None,
    state_init: StateInit | None = None,
    bounce: bool = True,
    timeout: float = CONFIRM_TIMEOUT,
) -> str:
    """Send one message from the operator wallet and wait until the network accepts it (seqno grows).

    "Accepted" means: the operator wallet executed the transaction and sent the message. Processing by the recipient
    (the escrow) is the next step; the caller confirms it by reading the escrow state.
    Returns the external message hash (for lookup in an explorer).
    """
    await wallet.refresh()
    seqno_before = await wallet.seqno() if wallet.is_active else 0
    msg = await wallet.transfer(
        destination=destination,
        amount=amount,
        body=body,
        state_init=state_init,
        bounce=bounce,
    )
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        await asyncio.sleep(3)
        await wallet.refresh()
        if wallet.is_active and await wallet.seqno() > seqno_before:
            return msg.normalized_hash
    raise OperatorSendError(
        f"the operator wallet seqno did not grow within {timeout:.0f} sec (message {msg.normalized_hash}); "
        "check the wallet in an explorer before retrying - otherwise a double send is possible"
    )


def fmt_gram(nano: int) -> str:
    return f"{nano / GRAM:.4f} GRAM"


def fmt_wallet_addr(addr: Address, testnet: bool) -> str:
    # Wallets are conventionally shown with a non-bounceable address ("0Q..." on testnet, "UQ..." on mainnet):
    # a transfer to a not yet deployed wallet will not bounce back to the sender.
    return addr.to_str(is_user_friendly=True, is_url_safe=True, is_bounceable=False, is_test_only=testnet)


def load_operator_wallet(client) -> WalletV5R1:
    """Operator wallet from OPERATOR_MNEMONIC. The mnemonic never ends up in an error text."""
    mnemonic = os.getenv("OPERATOR_MNEMONIC", "").strip()
    if not mnemonic:
        raise RuntimeError("OPERATOR_MNEMONIC is not set: run via the `operator` service (it reads .env.operator)")
    try:
        wallet, _, _, _ = WalletV5R1.from_mnemonic(client, mnemonic, mnemonic_type=MnemonicType.TON)
    except Exception as e:
        # The original exception is not shown: in theory it could contain part of the mnemonic
        raise RuntimeError(f"OPERATOR_MNEMONIC is invalid ({type(e).__name__}) - check the .env.operator file") from None
    return wallet


async def cmd_create() -> int:
    """Create a new wallet. The mnemonic goes only to the file; only the address goes to the screen."""
    network = get_network()
    if ENV_FILE.exists():
        print(f"File {ENV_FILE} already exists - a new wallet was NOT created (otherwise the old key would be lost).")
        return 1
    async with make_toncenter_client() as client:
        wallet, _, _, words = WalletV5R1.create(client, mnemonic_length=24, mnemonic_type=MnemonicType.TON)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    content = (
        f"# AmberShell operator wallet ({network}), created {created}. WalletV5R1, TON mnemonic (24 words).\n"
        f"# SECRET: do not commit, forward or show. {network} only!\n"
        f"# Address: {fmt_wallet_addr(wallet.address, network == 'testnet')}\n"
        f"OPERATOR_MNEMONIC={' '.join(words)}\n"
    )
    # 'x' - create the file only if it does not exist (protection against a race with the check above)
    with open(ENV_FILE, "x", encoding="utf-8", newline="\n") as f:
        f.write(content)
    del words, content
    print(f"Operator wallet created ({network}). The mnemonic was written to {ENV_FILE.name} - it was not printed.")
    print(f"Address (for top-ups): {fmt_wallet_addr(wallet.address, network == 'testnet')}")
    print(f"Same address, bounceable: {wallet.address.to_str(is_user_friendly=True, is_bounceable=True, is_test_only=network == 'testnet')}")
    print("The wallet appears on the network with its first outgoing transaction; it can be topped up already.")
    return 0


async def print_info(wallet: WalletV5R1, testnet: bool) -> None:
    await wallet.refresh()
    print(f"Address:   {fmt_wallet_addr(wallet.address, testnet)}")
    print(f"State:     {wallet.state.value}" + ("" if wallet.is_active else "  (deployed with the first outgoing transaction)"))
    print(f"Balance:   {fmt_gram(wallet.balance)}")
    print(f"seqno:     {await wallet.seqno() if wallet.is_active else 0}")


async def cmd_info() -> int:
    network = get_network()
    print(f"Network: {network}")
    async with make_toncenter_client() as client:
        await print_info(load_operator_wallet(client), network == "testnet")
    return 0


async def cmd_send_test() -> int:
    """Test transfer: signature, wallet auto-deploy (if first time), seqno growth."""
    network = get_network()
    if network != "testnet":
        print("send-test works on testnet only.")
        return 2
    async with make_toncenter_client() as client:
        wallet = load_operator_wallet(client)
        await wallet.refresh()
        seqno_before = await wallet.seqno() if wallet.is_active else 0
        if wallet.balance < TEST_AMOUNT + GRAM // 20:
            print(f"Not enough GRAM: {fmt_gram(wallet.balance)}. Top up the wallet (at least 0.06 GRAM is needed).")
            return 1
        print(f"Before: state {wallet.state.value}, balance {fmt_gram(wallet.balance)}, seqno {seqno_before}")
        print(f"Sending {fmt_gram(TEST_AMOUNT)} to deployer {TEST_RECIPIENT} ...")
        started = time.monotonic()
        try:
            msg_hash = await send_and_confirm(
                wallet, Address(TEST_RECIPIENT), TEST_AMOUNT, body="AmberShell operator test", bounce=False,
            )
        except OperatorSendError as e:
            print(f"Not confirmed: {e}")
            return 1
        print(f"Done in {time.monotonic() - started:.0f} sec (external message hash: {msg_hash})")
        await print_info(wallet, testnet=True)
        return 0


COMMANDS = {"create": cmd_create, "info": cmd_info, "send-test": cmd_send_test}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(f"Usage: python -m app.chain.operator_wallet {{{'|'.join(COMMANDS)}}}")
        sys.exit(2)
    sys.exit(asyncio.run(COMMANDS[sys.argv[1]]()))

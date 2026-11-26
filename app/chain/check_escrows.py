"""Dev tool: read testnet escrows, show what is inside and recompute their addresses.

Run (PowerShell, from the repository root):
    docker compose run --rm backend python -m app.chain.check_escrows
    docker compose run --rm backend python -m app.chain.check_escrows kQ...address... kQ...address...

Without arguments reads the escrows of deals 1-4 from the live testnet run.
Sends nothing and costs nothing: get-methods only.
"""
import asyncio
import sys
import time
from datetime import datetime, timezone

from ton_core import Address

from app.chain.client import get_network, make_toncenter_client
from app.chain.escrow_contract import ESCROW_VERSIONS, V2, V3, EscrowInit, escrow_address, version_by_code_hash
from app.chain.escrow_reader import EscrowData, read_escrow, to_usdt
from app.chain.testnet import KNOWN as KNOWN_TESTNET

# Escrows of test deals 1-4 on testnet
TESTNET_DEALS = [
    ("deal 1, Release, v0.1.0", "kQCbNflcuDD84sawe8GBM_ksKvU1Nzv-FxkdKzZTxXVk6uS6"),
    ("deal 2, Refund, v0.1.0", "kQA8_4KMc40GwyltQEQC-sa1ksMquhvE1m5g7so_popGN1R4"),
    ("deal 3, emergency exit, v0.1.0", "kQAvKYZSwmCTpucOVJPHA0CUBGWj25kn2Cj4tz8LWt5Z0T3p"),
    ("deal 4, cancel + late deposit, v0.2.0", "kQC3ZwNpFtGnp8RQqJLSMLoE-1acmfEvBzpU3PW4N9jpAgoq"),
]


def fmt_addr(addr: Address | None, testnet: bool, with_label: bool = True) -> str:
    if addr is None:
        return "- (empty)"
    # bounceable + test-only -> "kQ...", as in Acton and testnet explorers
    text = addr.to_str(is_user_friendly=True, is_url_safe=True, is_bounceable=True, is_test_only=testnet)
    if not testnet or not with_label:
        return text
    label = KNOWN_TESTNET.get(addr, "UNKNOWN ADDRESS")
    return f"{text}  ({label})"


def fmt_time(ts: int) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return f"{dt} ({'passed' if ts <= time.time() else 'not yet'})"


async def jetton_wallet_check(client, d: EscrowData, escrow_address: str) -> str:
    """Ask the minter which USDT wallet belongs to the escrow and compare with what the escrow stored.

    Match -> the escrow accepts deposits only from the real wallet of the real token (protection against fakes).
    """
    if d.jetton_wallet is None:
        return "no wallet yet - nothing to compare"
    try:
        stack = await client.run_get_method(d.jetton_minter, "get_wallet_address", [Address(escrow_address)])
    except Exception as e:
        return f"could not ask the minter: {type(e).__name__}: {e}"
    if len(stack) == 1 and isinstance(stack[0], Address) and stack[0] == d.jetton_wallet:
        return "matches the minter's answer"
    return f"DOES NOT MATCH: the minter answered {stack!r}"


async def address_check(client, d: EscrowData, escrow_addr: str) -> tuple[str, str | None]:
    """Recompute the escrow address from its data and code - it must match the real address.

    Initial data is reconstructed from the current data: at deploy state = 0, flags = 0, no USDT wallet yet,
    in v3 the emergency deadline cap is 0 (the contract sets it), the rest does not change. Exceptions - the emergency
    deadline (if moved by ExtendEmergency) and the operator (if the arbiter changed it with SetOperator): then the address
    will not match, and that is not a packing error. Returns (result, escrow version or None).
    """
    try:
        code = (await client.get_info(escrow_addr)).code
    except Exception as e:
        return f"could not get the code: {type(e).__name__}: {e}", None
    code_hash = code.hash.hex().upper() if code is not None else "no code"
    version = version_by_code_hash(code_hash)
    if version is None:
        return f"skipped: unknown code (hash {code_hash[:8]}...; known {', '.join(ESCROW_VERSIONS)})", None
    common = dict(
        deal_id=d.deal_id, emergency_at=d.emergency_at, amount=d.amount, terms_hash=d.terms_hash,
        customer=d.customer, executor=d.executor, fee_wallet=d.fee_wallet,
        operator=d.operator, arbiter=d.arbiter, jetton_minter=d.jetton_minter, version=version,
    )
    if version == V2:
        init = EscrowInit(fee_bps=d.fee_bps_or_cap, **common)
    else:
        init = EscrowInit(fee=d.fee_amount, **common)
    if escrow_address(init) == Address(escrow_addr):
        return f"matches (code v{version}, address recomputed from the data)", version
    return "DOES NOT MATCH (or the emergency deadline / operator was changed after the deploy)", version


def print_escrow(title: str, address: str, d: EscrowData, testnet: bool, wallet_check: str, addr_check: str,
                 version: str | None) -> None:
    print(f"\n=== {title}")
    print(f"  escrow address:   {address}")
    print(f"  address check:    {addr_check}")
    print(f"  state:          {d.state}  {d.state_name}")
    print(f"  failed transfers: {d.failed_transfers}" + ("  (none)" if d.failed_transfers == 0 else "  WARNING"))
    print(f"  dealId:           {d.deal_id}  (as UUID: {d.deal_uuid})")
    print(f"  amount:           {to_usdt(d.amount)} USDT  ({d.amount} min. units)")
    if version == V2:
        print(f"  fee:              {to_usdt(d.fee_amount)} USDT  ({d.fee_bps_or_cap} bps)")
    else:
        print(f"  fee:              {to_usdt(d.fee_amount)} USDT  (exact amount, v3)")
    print(f"  payout:           {to_usdt(d.payout_amount)} USDT")
    if version:
        print(f"  fee math:         {'matches the backend formula' if d.fee_math_ok(version) else 'DOES NOT MATCH'}")
    print(f"  terms hash:       {d.terms_hash_hex}")
    print(f"  emergency at:     {fmt_time(d.emergency_at)}")
    if version == V3:
        print(f"  deadline cap:     {fmt_time(d.fee_bps_or_cap) if d.fee_bps_or_cap else '- (not set yet)'}")
    print(f"  USDT wallet:      {fmt_addr(d.jetton_wallet, testnet, with_label=False)}")
    print(f"  wallet check:     {wallet_check}")
    print(f"  customer:         {fmt_addr(d.customer, testnet)}")
    print(f"  executor:         {fmt_addr(d.executor, testnet)}")
    print(f"  fee wallet:       {fmt_addr(d.fee_wallet, testnet)}")
    print(f"  operator:         {fmt_addr(d.operator, testnet)}")
    print(f"  arbiter:          {fmt_addr(d.arbiter, testnet)}")
    print(f"  minter:           {fmt_addr(d.jetton_minter, testnet)}")


async def main(addresses: list[str]) -> int:
    network = get_network()
    testnet = network == "testnet"
    if addresses:
        targets = [(f"escrow {i}", a) for i, a in enumerate(addresses, start=1)]
    elif testnet:
        targets = TESTNET_DEALS
    else:
        print("There is no default list on mainnet - pass escrow addresses as arguments.")
        return 2

    print(f"Network: {network}. Escrows: {len(targets)}. The request limit is respected - this takes a few seconds.")
    errors = 0
    started = time.monotonic()
    async with make_toncenter_client() as client:
        for title, address in targets:
            try:
                data = await read_escrow(client, address)
            except Exception as e:  # dev tool: show the error and move on
                errors += 1
                print(f"\n=== {title}\n  escrow address: {address}\n  ERROR: {type(e).__name__}: {e}")
                continue
            wallet_check = await jetton_wallet_check(client, data, address)
            addr_check, version = await address_check(client, data, address)
            print_escrow(title, address, data, testnet, wallet_check, addr_check, version)

    print(f"\nDone in {time.monotonic() - started:.1f} sec. Read: {len(targets) - errors}, errors: {errors}.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

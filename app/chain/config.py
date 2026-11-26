"""Blockchain settings. Public data only - no keys here.

CHAIN_MODE:
    simulate (default)      - no blockchain: money is simulated (dev deposit button, payout after 3 sec);
                              for frontend development without the network.
    chain                   - real escrows: "Accept" deploys an escrow, cancel/approve enqueue operations for the worker.
                              The network (testnet / mainnet) is set by TON_NETWORK, not CHAIN_MODE.
    testnet                 - old name of chain (accepted, normalised to chain internally).

Platform addresses (baked into every escrow): operator, arbiter, fee wallet, USDT minter. The web API needs the
operator address to compute the escrow address in advance - no key is needed for that. On testnet the test
addresses from app/chain/testnet.py are used by default; on mainnet all four variables are required.
"""
import os

from ton_core import Address

from app.chain import testnet
from app.chain.client import get_network

MODE_SIMULATE, MODE_CHAIN = "simulate", "chain"
_MODE_ALIASES = {"simulate": MODE_SIMULATE, "chain": MODE_CHAIN, "testnet": MODE_CHAIN}

_raw_mode = os.getenv("CHAIN_MODE", MODE_SIMULATE).strip().lower()
if _raw_mode not in _MODE_ALIASES:
    raise RuntimeError(f"CHAIN_MODE must be simulate or chain, not {_raw_mode!r}")
CHAIN_MODE = _MODE_ALIASES[_raw_mode]

CHAIN_ENABLED = CHAIN_MODE == MODE_CHAIN

_TESTNET_DEFAULTS = {
    "OPERATOR_ADDRESS": testnet.OPERATOR,
    "ARBITER_ADDRESS": testnet.ARBITER,
    "FEE_WALLET_ADDRESS": testnet.FEE_WALLET,
    "JETTON_MINTER_ADDRESS": testnet.TUSDT_MINTER,
}


def _address(name: str) -> Address:
    value = os.getenv(name, "").strip()
    if value:
        return Address(value)
    if get_network() == "testnet":
        return _TESTNET_DEFAULTS[name]
    raise RuntimeError(f"{name} is not set (required on mainnet)")


def platform_addresses() -> dict[str, Address]:
    """Platform addresses for the escrow initial data. Read on every call (tests may override the environment)."""
    return {
        "operator": _address("OPERATOR_ADDRESS"),
        "arbiter": _address("ARBITER_ADDRESS"),
        "fee_wallet": _address("FEE_WALLET_ADDRESS"),
        "jetton_minter": _address("JETTON_MINTER_ADDRESS"),
    }

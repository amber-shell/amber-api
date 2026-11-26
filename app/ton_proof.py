"""ton_proof verification - proof that the wallet connected via TON Connect belongs to the user.

The server issues a one-time payload, the wallet signs it with its key, the server checks the signature with the
wallet's public key - a foreign address (copied from an explorer) cannot be bound.

Format - per docs.ton.org/applications/ton-connect/how-to/ton-proof:
    message = "ton-proof-item-v2/" ++ workchain (int32 BE) ++ address hash (32 bytes)
              ++ domain length (uint32 LE) ++ domain (UTF-8) ++ timestamp (uint64 LE) ++ payload (UTF-8 as is)
    Ed25519 signature over sha256(0xFFFF ++ "ton-connect" ++ sha256(message)); for mainnet and testnet the signing
    domain is empty.
Checks: address = hash of the wallet state_init; public key - from state_init by a known wallet code (W5, V4R2, V3R2)
or, for the Telegram wallet ("trampoline" code), via the get_public_key get-method of an active account with the same
code; the signature; the domain is one of ours; timestamp within +-10 minutes; the network is the one the backend works
with. Payload single use is checked by the caller (main.py: deletion from wallet_challenges with RETURNING).
"""
import base64
import hashlib
import struct
from dataclasses import dataclass

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from ton_core import (
    CONTRACT_CODES, Address, Cell, ContractVersion, NetworkGlobalID, StateInit, WalletV3Data, WalletV4Data,
    WalletV5Data,
)

PROOF_PREFIX = b"ton-proof-item-v2/"
CONNECT_PREFIX = b"\xff\xff" + b"ton-connect"
TIMESTAMP_WINDOW = 600            # seconds: a signature older / from the future by more than 10 minutes - refusal
NETWORK_IDS = {"mainnet": "-239", "testnet": "-3"}


class TonProofError(ValueError):
    """Refusal reason code - sent to the frontend (wallet_proof_<code>)."""


def _code_hash(version: ContractVersion) -> bytes:
    return Cell.one_from_boc(CONTRACT_CODES[version]).hash


# Wallets whose key is read directly from state_init (data - per ton_core models)
CODE_V3R2 = _code_hash(ContractVersion.WalletV3R2)
CODE_V4R2 = _code_hash(ContractVersion.WalletV4R2)
CODE_V5R1 = _code_hash(ContractVersion.WalletV5R1)
# Telegram wallet: state_init holds a "trampoline", the key only via a get-method (hash checked against the docs: 9149ae51...)
CODE_WALLET_TG = _code_hash(ContractVersion.WalletTg)


@dataclass
class ProofInput:
    address: str           # raw address from TON Connect ("0:...")
    network: str           # "-239" | "-3"
    timestamp: int
    domain_value: str
    domain_length: int
    signature_b64: str
    payload: str
    state_init_b64: str
    public_key_hex: str | None = None   # account.publicKey, if the wallet reported it


def build_message(workchain: int, address_hash: bytes, domain: str, timestamp: int, payload: str) -> bytes:
    """The bytes the wallet signs (without the final hashing)."""
    domain_bytes = domain.encode("utf-8")
    return (PROOF_PREFIX
            + struct.pack(">i", workchain) + address_hash
            + struct.pack("<I", len(domain_bytes)) + domain_bytes
            + struct.pack("<Q", timestamp)
            + payload.encode("utf-8"))


def signing_digest(message: bytes) -> bytes:
    return hashlib.sha256(CONNECT_PREFIX + hashlib.sha256(message).digest()).digest()


def parse_state_init(state_init_b64: str) -> tuple[Cell, StateInit]:
    try:
        cell = Cell.one_from_boc(base64.b64decode(state_init_b64))
        return cell, StateInit.deserialize(cell.begin_parse())
    except Exception:
        raise TonProofError("bad_state_init") from None


def public_key_from_state_init(state: StateInit, network: NetworkGlobalID) -> bytes | None:
    """Key of a known wallet from its data. None - Telegram wallet (key via a get-method). Unknown - refusal."""
    if state.code is None or state.data is None:
        raise TonProofError("bad_state_init")
    code_hash = state.code.hash
    cs = state.data.begin_parse()
    try:
        if code_hash == CODE_V5R1:
            return WalletV5Data.deserialize(cs, network).public_key.as_bytes
        if code_hash == CODE_V4R2:
            return WalletV4Data.deserialize(cs).public_key.as_bytes
        if code_hash == CODE_V3R2:
            return WalletV3Data.deserialize(cs).public_key.as_bytes
    except Exception:
        raise TonProofError("bad_state_init") from None
    if code_hash == CODE_WALLET_TG:
        return None
    raise TonProofError("unsupported_wallet")


def check_proof(p: ProofInput, *, public_key: bytes, expected_network: str, allowed_domains: set[str],
                now: int) -> None:
    """Signature and proof fields (the key is already known). Error - TonProofError with the reason code."""
    if p.network != NETWORK_IDS[expected_network]:
        raise TonProofError("wrong_network")
    if p.domain_value not in allowed_domains or p.domain_length != len(p.domain_value.encode("utf-8")):
        raise TonProofError("wrong_domain")
    if abs(now - p.timestamp) > TIMESTAMP_WINDOW:
        raise TonProofError("expired")
    if p.public_key_hex and p.public_key_hex.lower() != public_key.hex():
        raise TonProofError("key_mismatch")
    try:
        address = Address(p.address)
        signature = base64.b64decode(p.signature_b64)
    except Exception:
        raise TonProofError("bad_proof") from None
    message = build_message(address.wc, address.hash_part, p.domain_value, p.timestamp, p.payload)
    try:
        VerifyKey(public_key).verify(signing_digest(message), signature)
    except (BadSignatureError, ValueError):
        raise TonProofError("bad_signature") from None


def make_tg_key_getter(client):
    """Telegram wallet key from the network: the account is active, its code is the same "trampoline", get-method get_public_key.
    A get-method alone is not enough (docs: "A key getter alone does not establish that the account is WalletTg")."""
    async def getter(address: Address) -> bytes:
        info = await client.get_info(address)
        code = info.code
        if info.state.value != "active" or code is None or code.hash != CODE_WALLET_TG:
            raise TonProofError("unsupported_wallet")
        stack = await client.run_get_method(address, "get_public_key")
        try:
            return int(stack[0]).to_bytes(32, "big")
        except Exception:
            raise TonProofError("unsupported_wallet") from None
    return getter


async def verify_ton_proof(p: ProofInput, *, expected_network: str, allowed_domains: set[str], now: int,
                           tg_public_key_getter=None) -> Address:
    """Full check. Returns the wallet address. tg_public_key_getter(address) -> bytes - for the Telegram wallet
    (reads the code and get_public_key of an active account; None - such wallets are not accepted)."""
    cell, state = parse_state_init(p.state_init_b64)
    try:
        address = Address(p.address)
    except Exception:
        raise TonProofError("bad_proof") from None
    # The wallet address is the hash of its state_init (wallets live in the base chain 0)
    if address.wc != 0 or address.hash_part != cell.hash:
        raise TonProofError("address_mismatch")
    network = NetworkGlobalID.MAINNET if expected_network == "mainnet" else NetworkGlobalID.TESTNET
    public_key = public_key_from_state_init(state, network)
    if public_key is None:
        if tg_public_key_getter is None:
            raise TonProofError("unsupported_wallet")
        public_key = await tg_public_key_getter(address)
    check_proof(p, public_key=public_key, expected_network=expected_network, allowed_domains=allowed_domains, now=now)
    return address

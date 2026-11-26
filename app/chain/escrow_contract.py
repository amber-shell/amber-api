"""Escrow contract address and its initial data - computed exactly as Acton computes them.

A TON contract address is the hash of StateInit (code + initial data). The backend computes the address BEFORE
deploying, stores it in the deal and sends the deploy. If Python packs the data even one bit differently from what
the contract expects, either the address will not match the real one or (worse) the contract will read shifted data.
So the packing is checked against Acton by a golden test (tests/test_escrow_address.py) and against the live escrow
of deal 4 on testnet.

The data format is defined by the contract: the EscrowStorage struct in blockchain/escrow/contracts/escrow-types.tolk.
    v2 (0.2.0): state uint8 | failedTransfers uint8 | dealId uint128 | feeBps uint16 | emergencyAt uint32 | amount coins |
                termsHash uint256 | jettonWallet address? | ^EscrowParties | ^EscrowAuthorities
    v3 (0.3.0): state uint8 | failedTransfers uint8 | dealId uint128 | emergencyAt uint32 | emergencyCap uint32 |
                amount coins | fee coins | termsHash uint256 | jettonWallet address? | ^EscrowParties | ^EscrowAuthorities
                (exact fee instead of a percentage; emergency deadline cap - 0 at deploy, set by the contract; SEC-14)
    EscrowParties     = customer, executor, feeWallet        (3 addresses in a separate cell)
    EscrowAuthorities = operatorAddress, arbiter, jettonMinter (3 addresses in a separate cell)
An address is 267 bits ('10' addr_std + '0' no anycast + workchain int8 + hash 256); an empty address? - '00'
(Tolk stdlib docs, .acton/tolk-stdlib/common.tolk). StateInit - without split_depth/special/library,
like AutoDeployAddress in the Acton wrapper (Escrow.fromStorage).

If the contract changes - new version = new code file in app/chain/contracts/, new ESCROW_CODE_HASH,
new golden values. Old deals stay on the old code.
"""
import json
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ton_core import Address, Cell, StateInit, begin_cell

from app.chain.escrow_reader import STATE_INITIALIZING

V2, V3 = "0.2.0", "0.3.0"
# All code versions the backend must understand while deals live on them.
# v0.2.0 - from `acton build`, matches the live escrow of deal 4 on testnet (getAddressInformation).
# v0.3.0 - from `acton build` (blockchain/escrow/build/Escrow.json).
ESCROW_VERSIONS = {
    V2: "B164E5B78BD7EB11618254E21A516B424148DE306D33E88AE75ED4488B5E407A",
    V3: "F69C7161DEDB52271BA2788237005D9FCD05D9C255BEF848A1AEB6836273D25E",
}
# Version for NEW escrows (stored in the deal on "Accept", deal_escrow.prepare_escrow). Currently v3:
# fee as an exact amount from the deal (app/money.deal_money). Already created v2 escrows live on their own code.
ESCROW_VERSION = V3
ESCROW_CODE_HASH = ESCROW_VERSIONS[ESCROW_VERSION]
_CONTRACTS_DIR = Path(__file__).parent / "contracts"

MAX_FEE_BPS = 1000          # v2: fee cap (10 %), otherwise InitEscrow refuses
MAX_FEE_DIVISOR = 10        # v3: fee x 10 <= amount (cap 10 % of the deposit)
MAX_EMERGENCY_EXTENSION = 365 * 86400   # v3: emergency deadline cap = original + one year (set by the contract)
_MAX_COINS = (1 << 120) - 1  # coins = VarUInteger 16: at most 15 bytes


class EscrowCodeError(Exception):
    """The contract code file is corrupted or of the wrong version - deploying is not allowed."""


@lru_cache(maxsize=4)
def escrow_code(version: str = ESCROW_VERSION) -> Cell:
    """Compiled escrow code. The hash is checked on every load: tampered code = a different address and foreign logic."""
    expected = ESCROW_VERSIONS.get(version)
    if expected is None:
        raise EscrowCodeError(f"unknown contract version {version!r}")
    path = _CONTRACTS_DIR / f"escrow-{version}.json"
    build = json.loads(path.read_text(encoding="utf-8"))
    code = Cell.one_from_boc(build["code_boc64"])
    actual = code.hash.hex().upper()
    if actual != expected or build.get("hash", "").upper() != expected:
        raise EscrowCodeError(f"code hash {actual} does not match the expected {expected} ({path.name})")
    return code


def version_by_code_hash(code_hash: str) -> str | None:
    """Escrow version by its code hash (from the network). None - not our contract or an unknown version."""
    code_hash = code_hash.upper()
    return next((v for v, h in ESCROW_VERSIONS.items() if h == code_hash), None)


def deal_id_from_uuid(deal_uuid: str) -> int:
    """Deal UUID (deals.id) -> contract dealId (128-bit number). Makes the escrow address unique per deal."""
    return uuid.UUID(deal_uuid).int


def terms_hash_from_hex(terms_hash: str) -> int:
    """Terms fingerprint (deals.terms_hash, 64 hex characters) -> contract termsHash (256-bit number)."""
    if len(terms_hash) != 64:
        raise ValueError(f"terms_hash must be 64 hex characters, not {len(terms_hash)}")
    return int(terms_hash, 16)


def _check_uint(name: str, value: int, bits: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < (1 << bits):
        raise ValueError(f"{name} must be an integer from 0 to 2^{bits}-1, not {value!r}")


@dataclass(frozen=True)
class EscrowInit:
    """Escrow initial data. Amounts are integer minimal USDT units (no float).

    state / failed_transfers / jetton_wallet are always initial at deploy (0, 0, None); other values are needed
    only for the packing golden test.

    Fee: v2 - percentage fee_bps (100 = 1 %); v3 - exact amount fee (deposit amount = executor amount + fee).
    Fields of the other version must be 0. emergency_cap (v3) is 0 at deploy - the contract sets the cap in InitEscrow.
    """

    deal_id: int
    emergency_at: int
    amount: int
    terms_hash: int
    customer: Address
    executor: Address
    fee_wallet: Address
    operator: Address
    arbiter: Address
    jetton_minter: Address
    fee_bps: int = 0
    fee: int = 0
    emergency_cap: int = 0
    version: str = ESCROW_VERSION
    state: int = STATE_INITIALIZING
    failed_transfers: int = 0
    jetton_wallet: Address | None = None

    def __post_init__(self) -> None:
        # Field width checks: a value that does not fit the field is either rejected by the Builder or (worse) truncated.
        if self.version not in ESCROW_VERSIONS:
            raise ValueError(f"unknown contract version {self.version!r}")
        _check_uint("state", self.state, 8)
        _check_uint("failed_transfers", self.failed_transfers, 8)
        _check_uint("deal_id", self.deal_id, 128)
        _check_uint("fee_bps", self.fee_bps, 16)
        _check_uint("emergency_at", self.emergency_at, 32)
        _check_uint("emergency_cap", self.emergency_cap, 32)
        _check_uint("terms_hash", self.terms_hash, 256)
        for name in ("amount", "fee"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= _MAX_COINS:
                raise ValueError(f"{name} must be an integer from 0 to 2^120-1, not {value!r}")
        if self.version == V2 and (self.fee or self.emergency_cap):
            raise ValueError("v2 has no fee and emergency_cap fields (the fee is fee_bps)")
        if self.version == V3 and self.fee_bps:
            raise ValueError("v3 has no fee_bps (the fee is the exact amount fee)")
        for name in ("customer", "executor", "fee_wallet", "operator", "arbiter", "jetton_minter"):
            if not isinstance(getattr(self, name), Address):
                raise ValueError(f"{name} must be an Address")
        if self.jetton_wallet is not None and not isinstance(self.jetton_wallet, Address):
            raise ValueError("jetton_wallet must be an Address or None")

    @property
    def fee_amount(self) -> int:
        """Fee in minimal units - exactly as the contract computes it."""
        return self.fee if self.version == V3 else self.amount * self.fee_bps // 10_000

    @property
    def payout_amount(self) -> int:
        return self.amount - self.fee_amount

    def check_deployable(self) -> None:
        """Rules without which the contract refuses InitEscrow (or the deal makes no sense). Call before deploying."""
        if self.state != STATE_INITIALIZING or self.failed_transfers != 0 or self.jetton_wallet is not None:
            raise ValueError("at deploy state = 0, failed_transfers = 0, jetton_wallet = None")
        if self.amount <= 0:
            raise ValueError("amount must be greater than 0")
        if self.version == V2 and self.fee_bps > MAX_FEE_BPS:
            raise ValueError(f"fee_bps must not exceed {MAX_FEE_BPS}")
        if self.version == V3:
            if self.fee * MAX_FEE_DIVISOR > self.amount:
                raise ValueError("the fee is more than 10 % of the deposit - the contract will refuse")
            if self.emergency_cap != 0:
                raise ValueError("emergency_cap is 0 at deploy: the contract sets the cap")


def build_data(init: EscrowInit) -> Cell:
    """Initial data cell - exactly EscrowStorage of its version, field by field."""
    parties = (
        begin_cell()
        .store_address(init.customer)
        .store_address(init.executor)
        .store_address(init.fee_wallet)
        .end_cell()
    )
    authorities = (
        begin_cell()
        .store_address(init.operator)
        .store_address(init.arbiter)
        .store_address(init.jetton_minter)
        .end_cell()
    )
    b = begin_cell().store_uint(init.state, 8).store_uint(init.failed_transfers, 8).store_uint(init.deal_id, 128)
    if init.version == V2:
        b = b.store_uint(init.fee_bps, 16).store_uint(init.emergency_at, 32).store_coins(init.amount)
    else:
        b = (b.store_uint(init.emergency_at, 32).store_uint(init.emergency_cap, 32)
             .store_coins(init.amount).store_coins(init.fee))
    return (
        b.store_uint(init.terms_hash, 256)
        .store_address(init.jetton_wallet)  # None -> '00' (empty address)
        .store_ref(parties)
        .store_ref(authorities)
        .end_cell()
    )


def build_state_init(init: EscrowInit) -> StateInit:
    """StateInit for the deploy: code of its version + initial data."""
    return StateInit(code=escrow_code(init.version), data=build_data(init))


def escrow_address(init: EscrowInit, workchain: int = 0) -> Address:
    """Address of the future escrow = workchain + StateInit hash. Matches Escrow.fromStorage(...).address in Acton."""
    return Address((workchain, build_state_init(init).serialize().hash))


# ---------------------------------------------------------------------------------------------------------------
# Operator commands. Message body = opcode (32 bits) + fields, like the structs (0x4553000N) in escrow-types.tolk.
# Checked against Acton golden values (scripts/golden-address.tolk, MSG lines) in tests/test_escrow_address.py.

OP_INIT_ESCROW = 0x45530001
OP_RELEASE = 0x45530002
OP_REFUND = 0x45530003
OP_CONFIRM_DEPOSIT = 0x45530004
OP_RETURN_TO_CUSTOMER = 0x45530005
OP_RETRY_TRANSFER = 0x45530006
OP_EXTEND_EMERGENCY = 0x45530007
OP_WITHDRAW_TON = 0x45530009
OP_CANCEL = 0x4553000A
OP_SET_OPERATOR = 0x4553000B   # v3 only


def _query_only(op: int, query_id: int) -> Cell:
    _check_uint("query_id", query_id, 64)
    return begin_cell().store_uint(op, 32).store_uint(query_id, 64).end_cell()


def init_escrow_body(query_id: int = 0) -> Cell:
    """InitEscrow - sent together with the deploy: the escrow checks parameters and asks the minter for its USDT wallet address."""
    return _query_only(OP_INIT_ESCROW, query_id)


def release_body(query_id: int) -> Cell:
    """Release - payout: amount - fee to the executor, fee to the fee wallet. Only from FUNDED."""
    return _query_only(OP_RELEASE, query_id)


def refund_body(query_id: int) -> Cell:
    """Refund - full refund to the customer. Only from FUNDED."""
    return _query_only(OP_REFUND, query_id)


def cancel_body(query_id: int) -> Cell:
    """Cancel - cancellation before the deposit (INITIALIZING / AWAITING_DEPOSIT -> CANCELLED)."""
    return _query_only(OP_CANCEL, query_id)


def withdraw_ton_body(query_id: int) -> Cell:
    """WithdrawTon - return the remaining GRAM of a closed deal to the operator (CANCELLED keeps a 0.15 reserve)."""
    return _query_only(OP_WITHDRAW_TON, query_id)


def extend_emergency_body(query_id: int, new_emergency_at: int) -> Cell:
    """ExtendEmergency - move the emergency deadline forward only (until the deal is closed)."""
    _check_uint("query_id", query_id, 64)
    _check_uint("new_emergency_at", new_emergency_at, 32)
    return (
        begin_cell()
        .store_uint(OP_EXTEND_EMERGENCY, 32)
        .store_uint(query_id, 64)
        .store_uint(new_emergency_at, 32)
        .end_cell()
    )


# Watcher emergency commands

RETRY_PAYOUT, RETRY_FEE, RETRY_REFUND = 1, 2, 3   # kind in RetryTransfer (= queryId of the original transfer in the contract)


def confirm_deposit_body(query_id: int) -> Cell:
    """ConfirmDeposit - the deposit arrived "silently" (no notification), the USDT wallet balance is verified: AWAITING -> FUNDED."""
    return _query_only(OP_CONFIRM_DEPOSIT, query_id)


def return_to_customer_body(query_id: int, amount: int) -> Cell:
    """ReturnToCustomer - send amount (min. units) from the escrow USDT wallet ONLY to the customer. Outside FUNDED."""
    _check_uint("query_id", query_id, 64)
    if not isinstance(amount, int) or isinstance(amount, bool) or not 0 < amount <= _MAX_COINS:
        raise ValueError(f"amount out of the coins range: {amount!r}")
    return begin_cell().store_uint(OP_RETURN_TO_CUSTOMER, 32).store_uint(query_id, 64).store_coins(amount).end_cell()


def retry_transfer_body(query_id: int, kind: int) -> Cell:
    """RetryTransfer - retry a transfer: the contract picks the recipient and amount (1 payout, 2 fee, 3 refund)."""
    _check_uint("query_id", query_id, 64)
    if kind not in (RETRY_PAYOUT, RETRY_FEE, RETRY_REFUND):
        raise ValueError(f"unknown retry kind: {kind!r}")
    return begin_cell().store_uint(OP_RETRY_TRANSFER, 32).store_uint(query_id, 64).store_uint(kind, 8).end_cell()


def set_operator_body(query_id: int, new_operator: Address) -> Cell:
    """(v3, SEC-14) SetOperator - the arbiter replaces the operator address (key stolen). Sent only by the arbiter wallet."""
    _check_uint("query_id", query_id, 64)
    if not isinstance(new_operator, Address):
        raise ValueError("new_operator must be an Address")
    return begin_cell().store_uint(OP_SET_OPERATOR, 32).store_uint(query_id, 64).store_address(new_operator).end_cell()

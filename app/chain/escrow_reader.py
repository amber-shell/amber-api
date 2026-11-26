"""Reading the escrow contract: the get_escrow_data get-method.

These are the watcher's "eyes": money statuses (funded, completed, refunded) are set by the backend only
from what it has read here itself, never from the frontend's word.

The response format is defined by the contract: the EscrowData struct in
blockchain/escrow/contracts/escrow-types.tolk. The get-method spreads it onto the stack in field order:
9 numbers, then jettonWallet (address or empty) and 6 addresses - 16 values in total.
If the contract changes (new fields / different order), this file must change with it -
so the length and types are checked strictly.
"""
import uuid
from dataclasses import dataclass
from decimal import Decimal

from ton_core import Address

# Contract states (STATE_* constants in escrow-types.tolk)
STATE_INITIALIZING = 0
STATE_AWAITING_DEPOSIT = 1
STATE_FUNDED = 2
STATE_RELEASED = 3
STATE_REFUNDED = 4
STATE_CANCELLED = 5

STATE_NAMES = {
    STATE_INITIALIZING: "INITIALIZING (waiting for the minter)",
    STATE_AWAITING_DEPOSIT: "AWAITING_DEPOSIT (waiting for the deposit)",
    STATE_FUNDED: "FUNDED (money deposited)",
    STATE_RELEASED: "RELEASED (paid out to the executor)",
    STATE_REFUNDED: "REFUNDED (refunded to the customer)",
    STATE_CANCELLED: "CANCELLED (cancelled before the deposit)",
}

# failedTransfers bits (failed transfers; retry - RetryTransfer)
FAILED_PAYOUT = 1  # payout to the executor
FAILED_FEE = 2     # fee
FAILED_REFUND = 4  # refund to the customer (and emergency refund)

USDT_DECIMALS = 6  # USDT and our tUSDT have 6 decimals: 1 USDT = 1 000 000 minimal units

_STACK_SIZE = 16
_INT_FIELDS = 9


class EscrowReadError(Exception):
    """The contract response does not look like EscrowData - reading further is dangerous."""


@dataclass(frozen=True)
class EscrowData:
    """Escrow contract snapshot. Amounts are integer minimal units (no float)."""

    state: int
    failed_transfers: int
    emergency_at: int        # unix time of the emergency deadline
    deal_id: int             # deal UUID as a 128-bit number
    amount: int
    # Field No. 5: in v2 - feeBps (fee percentage), in v3 - emergencyCap (emergency deadline cap, SEC-14).
    # The version is determined by the escrow code hash (escrow_contract.version_by_code_hash), not by the value itself.
    fee_bps_or_cap: int
    fee_amount: int
    payout_amount: int
    terms_hash: int          # SHA-256 of the terms as a 256-bit number
    jetton_wallet: Address | None  # the escrow's USDT wallet; None until the minter answers
    customer: Address
    executor: Address
    fee_wallet: Address
    operator: Address
    arbiter: Address
    jetton_minter: Address

    @property
    def state_name(self) -> str:
        return STATE_NAMES.get(self.state, f"UNKNOWN STATE {self.state}")

    @property
    def deal_uuid(self) -> str:
        """dealId back to a UUID string - the form in which the deal is stored in the database (deals.id)."""
        return str(uuid.UUID(int=self.deal_id))

    @property
    def terms_hash_hex(self) -> str:
        """Terms fingerprint in the form stored in the database (deals.terms_hash, 64 hex characters)."""
        return f"{self.terms_hash:064x}"

    def fee_math_ok(self, version: str) -> bool:
        """The contract computed the money the same way as the backend. v2: fee = amount x feeBps // 10000; v3: fee is an exact
        amount of at most 10 % of the deposit. In both: payout = deposit - fee."""
        if self.payout_amount != self.amount - self.fee_amount:
            return False
        if version == "0.2.0":
            return self.fee_amount == self.amount * self.fee_bps_or_cap // 10_000
        return 0 <= self.fee_amount * 10 <= self.amount


def to_usdt(units: int) -> Decimal:
    """Minimal units -> USDT (for display only; compute in integer units)."""
    return Decimal(units).scaleb(-USDT_DECIMALS)


def _parse_stack(stack: list) -> EscrowData:
    if len(stack) != _STACK_SIZE:
        raise EscrowReadError(f"expected {_STACK_SIZE} values, got {len(stack)}")

    ints = stack[:_INT_FIELDS]
    for i, value in enumerate(ints):
        # bool is a subclass of int in Python, it is not accepted
        if not isinstance(value, int) or isinstance(value, bool):
            raise EscrowReadError(f"value No. {i} must be a number, got {type(value).__name__}")

    jetton_wallet = stack[_INT_FIELDS]
    if jetton_wallet is not None and not isinstance(jetton_wallet, Address):
        raise EscrowReadError(f"jettonWallet must be an address or empty, got {type(jetton_wallet).__name__}")

    addresses = stack[_INT_FIELDS + 1:]
    for i, value in enumerate(addresses, start=_INT_FIELDS + 1):
        if not isinstance(value, Address):
            raise EscrowReadError(f"value No. {i} must be an address, got {type(value).__name__}")

    return EscrowData(*ints, jetton_wallet, *addresses)


async def read_escrow(client, address: str | Address) -> EscrowData:
    """Read the escrow. Free (a get-method is not a transaction), but uses the toncenter request limit.

    Errors: RunGetMethodError (no contract / not our code), tonutils network errors, EscrowReadError.
    """
    stack = await client.run_get_method(address, "get_escrow_data")
    return _parse_stack(stack)


async def read_jetton_balance(client, jetton_wallet: str | Address) -> int:
    """Balance of the USDT wallet (jetton wallet) in minimal units.

    Standard TEP-74 get-method `get_wallet_data` -> (balance, owner, master, wallet_code). The wallet appears on the
    network only with the first incoming transfer: until then (uninit/nonexist) - balance 0.
    """
    address = Address(jetton_wallet) if isinstance(jetton_wallet, str) else jetton_wallet
    info = await client.get_info(address)
    if info.state.value != "active":
        return 0
    stack = await client.run_get_method(address, "get_wallet_data")
    if not stack or not isinstance(stack[0], int) or isinstance(stack[0], bool) or stack[0] < 0:
        raise EscrowReadError(f"get_wallet_data: unexpected response {stack!r}")
    return stack[0]

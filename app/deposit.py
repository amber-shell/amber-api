"""Customer deposit with gas paid by the platform.

The customer's wallet signs the transfer "N USDT to the deal escrow" without sending it (signMessage); the operator
wallet delivers the signed message and pays the gas. USDT goes directly from the customer's wallet to the escrow.

How it works in TON:
  1. The backend builds a jetton transfer (TEP-74): a message to the customer's USDT wallet "send N to the escrow,
     notify the escrow with forward_ton_amount, TON change to the operator". This is the TON Connect request
     (`build_deposit_request`).
  2. The customer's W5 wallet signs it with `signMessage` (without sending) and returns `internalBoc` -
     an internal message to its own wallet with an `internal_signed` body (0x73696e74).
  3. The backend parses the signed message (`inspect_signed`) and checks: exactly one transfer, exactly the deal
     amount, to this deal's escrow, from the customer's USDT wallet, signed with the customer's wallet key. Otherwise
     anything could be sent at the platform's gas expense.
  4. The worker (operation `relay_deposit`) sends this message from the operator wallet to the customer's
     wallet, attaching RELAY_VALUE TON: the W5 wallet checks the signature and performs the transfer using the
     attached TON. If the wallet does not exist yet - together with its `init` (Tonkeeper puts it into the signature).

Specifics (verified with Tonkeeper 26.11.1):
  - the wallet sets `valid_until` in the signature to "forever" (0xFFFFFFFF) - we keep the expiry ourselves: it is
    encoded in the transfer query_id (`make_query_id` / `query_expires`), and the server will not deliver an expired one;
  - if there is no USDT on the wallet, the transfer bounces and the attached TON stays with the customer - so before
    delivery we check the customer's USDT wallet balance and limit the number of deliveries (per deal, per day);
  - send mode 3 skips the action when TON is short, but seqno grows anyway - the signature is "burned";
    hence RELAY_VALUE = transfer 0.3 + a margin for wallet gas and its creation.

W5R1 body format (from tonutils `WalletV5R1._build_msg_cell` / `_pack_actions`):
  op:uint32 wallet_id:uint32 valid_until:uint32 seqno:uint32 out_actions:(Maybe ^OutList) has_other_actions:(## 1)
  signature:bits512 - Ed25519 signature over the hash of the cell without the last 512 bits.
"""
import base64
import os
import secrets
from dataclasses import dataclass, field

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from ton_core import Address, Builder, Cell, MessageAny, OutAction

from app.ton_proof import CODE_V5R1, NETWORK_IDS

OP_INTERNAL_SIGNED = 0x73696E74
OP_JETTON_TRANSFER = 0x0F8A7EA5
DEPOSIT_VALUE = 300_000_000        # 0.3 TON attached to the jetton transfer (as DEPOSIT_VALUE in the Acton script); the rest is returned
DEPOSIT_FORWARD_TON = 50_000_000   # 0.05 TON for the escrow notification - without it the escrow will not learn about the deposit
REQUEST_TTL = 5 * 60               # confirmation window in the wallet (validUntil in the TON Connect request)
SIGNED_TTL = 15 * 60               # how long the server is willing to deliver a signed request (expiry encoded in the transfer query_id)
# How much TON is attached to the signed transfer: 0.3 for the jetton transfer (change returns to the operator) + a margin
# for the customer's wallet gas. Measured on testnet (the wallet was created in the same transaction): gas 0.000475 +
# forwarding 0.00008 ~ 0.00056 TON. A margin of 0.01 is ~18 times the measurement: if short, mode 3 would skip the
# transfer and "burn" the signature; a bigger margin would stay with the customer at the operator's expense (SEC-04).
RELAY_VALUE = DEPOSIT_VALUE + 10_000_000
RELAYS_PER_DEAL = 3                # more deliveries per deal - only via support
RELAYS_PER_CUSTOMER_DAY = 5        # deliveries per customer per day (operator wallet protection, SEC-04)

# Wallet without SignMessage: the customer sends the transfer (sendTransaction),
# and if the wallet is short of TON, the operator sends TON for gas beforehand. A jetton transfer, per the wallet code
# (calcMinimalTransferAmount in the jetton contract), needs ~ forward_ton 0.05 + gas of two wallets + storage reserve
# ~ 0.07 TON; we use 0.1. The transfer change returns to whoever paid the gas (response_destination).
SEND_DEPOSIT_VALUE = 100_000_000   # 0.1 TON attached to the jetton transfer the customer sends
TOPUP_NEED = SEND_DEPOSIT_VALUE + 10_000_000   # 0.11: this much TON must be on the wallet to send the transfer
TOPUP_VALUE = TOPUP_NEED           # how much we send (wallet gas including its creation ~ 0.0006)
TOPUPS_PER_DEAL = 1                # once per deal
TOPUPS_PER_CUSTOMER_DAY = 2        # per customer per day
# Disabled by default (SEC-04): the TON reaches the customer BEFORE they
# have done anything and cannot be taken back - deal -> "Accept" -> "Deposit" -> cancel = +0.11 TON for yourself, and
# with several accounts it becomes a farm. The code is kept: it may be needed (e.g. only for verified customers).
# When disabled: a wallet without SignMessage pays gas itself (~0.1 TON must be on the wallet, the change returns to it).
DEPOSIT_TOPUP_ENABLED = os.getenv("DEPOSIT_TOPUP_ENABLED", "0") == "1"
QUERY_RANDOM_BITS = 24             # query_id = (expiry, unix) << 24 | 24 random bits


def make_query_id(expires_at: int) -> int:
    """Transfer query_id with the expiry inside: the upper bits are the unix time until which the server delivers the request."""
    return (expires_at << QUERY_RANDOM_BITS) | secrets.randbits(QUERY_RANDOM_BITS)


def query_expires(query_id: int) -> int:
    return query_id >> QUERY_RANDOM_BITS


class DepositError(ValueError):
    """Error code for the frontend (errors.<code>)."""


def friendly(address: Address, testnet: bool, bounceable: bool = True) -> str:
    return address.to_str(is_user_friendly=True, is_bounceable=bounceable, is_url_safe=True, is_test_only=testnet)


def jetton_transfer_body(amount: int, escrow: Address, response: Address, query_id: int,
                         forward_ton: int = DEPOSIT_FORWARD_TON) -> Cell:
    """TEP-74 transfer: op, query_id, amount, destination, response_destination, custom_payload (none),
    forward_ton_amount, forward_payload (empty, "in the same cell") - like AskToTransfer in the Acton deposit script."""
    b = Builder()
    b.store_uint(OP_JETTON_TRANSFER, 32)
    b.store_uint(query_id, 64)
    b.store_coins(amount)
    b.store_address(escrow)
    b.store_address(response)
    b.store_bit(0)                      # custom_payload: none
    b.store_coins(forward_ton)
    b.store_bit(0)                      # forward_payload: Either, left branch (empty)
    return b.end_cell()


def build_deposit_request(*, amount: int, escrow: Address, customer: Address, customer_jetton_wallet: Address,
                          response: Address, network: str, now: int, value: int = DEPOSIT_VALUE) -> dict:
    """TON Connect request (`signMessage` / `sendTransaction`): one transfer - from the customer's USDT wallet to the escrow.
    value - TON attached: DEPOSIT_VALUE for worker delivery, SEND_DEPOSIT_VALUE when the customer sends it."""
    testnet = network == "testnet"
    body = jetton_transfer_body(amount, escrow, response, make_query_id(now + SIGNED_TTL))
    return {
        "validUntil": now + REQUEST_TTL,
        "network": NETWORK_IDS[network],
        "from": customer.to_str(is_user_friendly=False),
        "messages": [{
            # The jetton wallet is a contract: bounceable address, as the TON Connect spec requires
            "address": friendly(customer_jetton_wallet, testnet, bounceable=True),
            "amount": str(value),
            "payload": base64.b64encode(body.to_boc()).decode(),
        }],
    }


@dataclass
class SignedDeposit:
    """What the wallet-signed message contains - for checks and for the log."""
    dest: Address
    bounce: bool
    value: int
    has_init: bool
    wallet_id: int
    valid_until: int
    seqno: int
    signing_hash: bytes
    signature: bytes
    actions: list[dict] = field(default_factory=list)
    has_other_actions: bool = False
    init_code_hash: str | None = None
    init_public_key: bytes | None = None
    init_hash: bytes | None = None

    def summary(self) -> dict:
        return {
            "dest": self.dest.to_str(is_user_friendly=False), "bounce": self.bounce, "value": self.value,
            "has_init": self.has_init, "init_code_hash": self.init_code_hash, "wallet_id": self.wallet_id,
            "valid_until": self.valid_until, "seqno": self.seqno, "has_other_actions": self.has_other_actions,
            "actions": self.actions,
        }


def _load_out_list(cell: Cell) -> list:
    """OutList is a linked list "from the end": [ref to previous][action]. An empty list is an empty cell."""
    actions = []
    for _ in range(256):                 # W5 allows at most 255 actions - protection against infinite loops
        if not cell.bits and not cell.refs:
            return list(reversed(actions))
        s = cell.begin_parse()
        prev = s.load_ref()
        actions.append(OutAction.deserialize(s))
        cell = prev
    raise DepositError("deposit_bad_signed")


def inspect_signed(internal_boc_b64: str) -> SignedDeposit:
    """Parse the internalBoc from `signMessage`. Checks nothing against the deal - only reads (format error -
    DepositError). The deal check is `check_signed`."""
    try:
        cell = Cell.one_from_boc(base64.b64decode(internal_boc_b64))
        msg = MessageAny.deserialize(cell.begin_parse())
    except Exception:
        raise DepositError("deposit_bad_signed") from None
    if not msg.is_internal:
        raise DepositError("deposit_bad_signed")
    body: Cell = msg.body
    if len(body.bits) < 32 + 96 + 2 + 512:
        raise DepositError("deposit_bad_signed")

    # The signature is the last 512 bits; the hash of the cell without them (with the same refs) is signed
    signing = Builder().store_bits(body.bits[:-512])
    for ref in body.refs:
        signing.store_ref(ref)
    signing_cell = signing.end_cell()
    signature = body.bits[-512:].tobytes()

    try:
        s = signing_cell.begin_parse()
        op = s.load_uint(32)
        wallet_id, valid_until, seqno = s.load_uint(32), s.load_uint(32), s.load_uint(32)
        out_cell = s.load_ref() if s.load_bit() else None
        has_other = bool(s.load_bit())
    except Exception:
        raise DepositError("deposit_bad_signed") from None
    if op != OP_INTERNAL_SIGNED:
        raise DepositError("deposit_bad_signed")

    actions = []
    for a in (_load_out_list(out_cell) if out_cell is not None else []):
        item = {"type": a.type_, "mode": a.mode}
        if a.type_ == "action_send_msg" and a.out_msg is not None and a.out_msg.is_internal:
            info = a.out_msg.info
            item.update(dest=info.dest, value=info.value_coins, bounce=info.bounce)
            b = a.out_msg.body
            try:
                bs = b.begin_parse()
                if len(b.bits) >= 32 and bs.preload_uint(32) == OP_JETTON_TRANSFER:
                    bs.skip_bits(32)
                    item.update(jetton_query_id=bs.load_uint(64), jetton_amount=bs.load_coins(),
                                jetton_destination=bs.load_address(), jetton_response=bs.load_address())
                    bs.load_maybe_ref()
                    item["jetton_forward_ton"] = bs.load_coins()
            except Exception:
                item["jetton_parse_error"] = True
        actions.append(item)

    init_code_hash = init_public_key = init_hash = None
    if msg.init is not None:
        init_hash = msg.init.serialize().hash
    if msg.init is not None and msg.init.code is not None:
        init_code_hash = msg.init.code.hash.hex()
        if msg.init.code.hash == CODE_V5R1 and msg.init.data is not None:
            try:
                ds = msg.init.data.begin_parse()
                ds.skip_bits(1 + 32 + 32)          # is_signature_allowed, seqno, wallet_id
                init_public_key = ds.load_bytes(32)
            except Exception:
                init_public_key = None

    return SignedDeposit(
        dest=msg.info.dest, bounce=msg.info.bounce, value=msg.info.value_coins, has_init=msg.init is not None,
        wallet_id=wallet_id, valid_until=valid_until, seqno=seqno, signing_hash=signing_cell.hash,
        signature=signature, actions=actions, has_other_actions=has_other,
        init_code_hash=init_code_hash, init_public_key=init_public_key, init_hash=init_hash,
    )


def check_signed(sd: SignedDeposit, *, customer: Address, customer_jetton_wallet: Address, escrow: Address,
                 amount: int, public_key: bytes | None, now: int) -> None:
    """The worker delivers only a correctly signed transfer: otherwise DepositError with the reason code."""
    if sd.dest != customer:
        raise DepositError("deposit_wrong_wallet")
    if sd.has_other_actions or len(sd.actions) != 1:
        raise DepositError("deposit_wrong_content")
    a = sd.actions[0]
    if (a.get("type") != "action_send_msg" or a.get("dest") != customer_jetton_wallet
            or a.get("jetton_amount") != amount or a.get("jetton_destination") != escrow
            or a.get("jetton_forward_ton", 0) < DEPOSIT_FORWARD_TON):
        raise DepositError("deposit_wrong_content")
    # The wallet sets valid_until to "forever" - the server takes its own expiry from the query_id it issued
    if sd.valid_until <= now or query_expires(a.get("jetton_query_id", 0)) <= now:
        raise DepositError("deposit_expired")
    if public_key is None:
        raise DepositError("deposit_no_public_key")
    try:
        VerifyKey(public_key).verify(sd.signing_hash, sd.signature)
    except (BadSignatureError, ValueError):
        raise DepositError("deposit_bad_signature") from None


async def customer_jetton_wallet(client, minter: Address, owner: Address) -> Address:
    """The owner's USDT wallet - from the minter's answer (get_wallet_address)."""
    stack = await client.run_get_method(minter, "get_wallet_address", [owner])
    if len(stack) != 1 or not isinstance(stack[0], Address):
        raise DepositError("deposit_chain_unavailable")
    return stack[0]


async def wallet_public_key(client, wallet: Address, sd: SignedDeposit | None = None) -> tuple[bytes | None, dict]:
    """Customer wallet key: for an active wallet - get_public_key, for a not yet created one - from the stateInit in the
    message (the address must be the hash of this stateInit). The second value is info for the log (state, seqno)."""
    info = await client.get_info(wallet)
    state = info.state.value
    meta = {"state": state, "code_v5r1": bool(info.code is not None and info.code.hash == CODE_V5R1)}
    if state == "active":
        try:
            meta["seqno"] = int((await client.run_get_method(wallet, "seqno"))[0])
        except Exception:
            meta["seqno"] = None
        try:
            return int((await client.run_get_method(wallet, "get_public_key"))[0]).to_bytes(32, "big"), meta
        except Exception:
            return None, meta
    # The wallet does not exist yet: take the key from stateInit only if the address is the hash of exactly this stateInit
    if sd is not None and sd.init_public_key is not None and sd.init_hash == wallet.hash_part:
        return sd.init_public_key, meta
    return None, meta


def relay_parts(internal_boc_b64: str):
    """For delivery: (customer wallet address, signed W5 body, init or None) from the signed message."""
    cell = Cell.one_from_boc(base64.b64decode(internal_boc_b64))
    msg = MessageAny.deserialize(cell.begin_parse())
    return msg.info.dest, msg.body, msg.init


def relay_precheck(*, deal_status: str, escrow_state: int, wallet_seqno: int, signed_seqno: int,
                   jetton_balance: int, amount: int, now: int, expires_at: int) -> str | None:
    """Whether the request can be delivered right now. None - yes; otherwise the reason (operation result code).
    Pure function - tests in tests/test_deposit.py."""
    from app.chain.escrow_reader import STATE_AWAITING_DEPOSIT
    if deal_status != "accepted" or escrow_state != STATE_AWAITING_DEPOSIT:
        return "not_awaiting"          # the deal was cancelled or already paid - nothing to deliver
    if wallet_seqno != signed_seqno:
        return "stale_signature"       # the customer's wallet made another operation - the signature is no longer valid
    if jetton_balance < amount:
        return "no_funds"              # the transfer would bounce and our TON would go to the customer
    if expires_at <= now:
        return "expired"
    return None


def topup_precheck(*, deal_status: str, escrow_state: int, ton_balance: int, jetton_balance: int,
                   amount: int) -> str | None:
    """Whether TON for gas can be sent right now. None - yes; otherwise the reason (operation result code).
    Pure function - tests in tests/test_deposit.py."""
    from app.chain.escrow_reader import STATE_AWAITING_DEPOSIT
    if deal_status != "accepted" or escrow_state != STATE_AWAITING_DEPOSIT:
        return "not_awaiting"          # the deal was cancelled or already paid
    if jetton_balance < amount:
        return "no_funds"              # without USDT the transfer will not go through - the TON would be given away for nothing
    if ton_balance >= TOPUP_NEED:
        return "not_needed"            # the wallet has enough TON of its own for the transfer
    return None

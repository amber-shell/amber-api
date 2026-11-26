"""Deposit (app/deposit.py): parsing a transfer signed by a W5 wallet and checking its content.

The signed body is built by tonutils itself (WalletV5R1, op internal_signed), not by the formula from app/deposit.py -
so the test catches a format mismatch rather than repeating it."""
import asyncio
import base64

import pytest
from nacl.signing import SigningKey
from ton_core import Address, Cell, InternalMessage, NetworkGlobalID, PrivateKey, WalletV5Params
from ton_core.contrib.contracts.opcodes import OpCode
from tonutils.contracts.wallet import WalletV5R1
from tonutils.contracts.wallet.messages import TONTransferBuilder

from app.chain.escrow_reader import STATE_AWAITING_DEPOSIT, STATE_CANCELLED
from app.deposit import (
    DEPOSIT_FORWARD_TON, DEPOSIT_VALUE, SIGNED_TTL, DepositError, build_deposit_request, check_signed, inspect_signed,
    SEND_DEPOSIT_VALUE, TOPUP_NEED, jetton_transfer_body, make_query_id, query_expires, relay_parts, relay_precheck,
    topup_precheck,
)

NOW = 1_800_000_000
ESCROW = Address("0:" + "60" * 32)
JW = Address("0:" + "11" * 32)
OPERATOR = Address("0:" + "22" * 32)
AMOUNT = 600_000_000


class FakeClient:
    network = NetworkGlobalID.TESTNET


def signed_boc(key: SigningKey, *, amount=AMOUNT, dest=ESCROW, jw=JW, seqno=3, valid_until=0xFFFFFFFF, extra=0,
               expires=NOW + SIGNED_TTL):
    wallet = WalletV5R1.from_private_key(FakeClient(), PrivateKey(key.encode()))
    body = jetton_transfer_body(amount, dest, OPERATOR, make_query_id(expires))
    msgs = [TONTransferBuilder(destination=jw, amount=DEPOSIT_VALUE, body=body, bounce=True)]
    msgs += [TONTransferBuilder(destination=OPERATOR, amount=1, body=None) for _ in range(extra)]
    params = WalletV5Params(seqno=seqno, valid_until=valid_until, op_code=OpCode.AUTH_SIGNED_INTERNAL)
    ext = asyncio.run(wallet.build_external_message(msgs, params))
    # How the wallet returns it in signMessage: an internal message to its own address with this body
    internal = InternalMessage(dest=wallet.address, value=0, body=ext.body, bounce=True)
    return wallet.address, base64.b64encode(internal.serialize().to_boc()).decode()


def test_request_shape():
    customer = Address("0:" + "33" * 32)
    r = build_deposit_request(amount=AMOUNT, escrow=ESCROW, customer=customer, customer_jetton_wallet=JW,
                              response=OPERATOR, network="testnet", now=NOW)
    assert r["validUntil"] == NOW + 300 and r["network"] == "-3" and r["from"] == "0:" + "33" * 32
    (m,) = r["messages"]
    assert Address(m["address"]) == JW and m["address"][0] == "k" and m["amount"] == str(DEPOSIT_VALUE)
    body = Cell.one_from_boc(base64.b64decode(m["payload"])).begin_parse()
    assert body.load_uint(32) == 0x0F8A7EA5
    assert query_expires(body.load_uint(64)) == NOW + SIGNED_TTL   # the request expiry is encoded in query_id
    assert body.load_coins() == AMOUNT and body.load_address() == ESCROW and body.load_address() == OPERATOR
    assert body.load_bit() == 0 and body.load_coins() == DEPOSIT_FORWARD_TON and body.load_bit() == 0


def test_signed_ok():
    key = SigningKey.generate()
    addr, boc = signed_boc(key)
    sd = inspect_signed(boc)
    assert sd.dest == addr and sd.seqno == 3 and len(sd.actions) == 1
    a = sd.actions[0]
    assert a["dest"] == JW and a["jetton_amount"] == AMOUNT and a["jetton_destination"] == ESCROW
    check_signed(sd, customer=addr, customer_jetton_wallet=JW, escrow=ESCROW, amount=AMOUNT,
                 public_key=bytes(key.verify_key), now=NOW)


def reason(boc, key, **kw):
    sd = inspect_signed(boc)
    args = dict(customer=sd.dest, customer_jetton_wallet=JW, escrow=ESCROW, amount=AMOUNT,
                public_key=bytes(key.verify_key), now=NOW)
    args.update(kw)
    with pytest.raises(DepositError) as e:
        check_signed(sd, **args)
    return str(e.value)


def test_rejections():
    key, other = SigningKey.generate(), SigningKey.generate()
    _, good = signed_boc(key)
    assert reason(signed_boc(key, amount=AMOUNT - 1)[1], key) == "deposit_wrong_content"
    assert reason(signed_boc(key, dest=OPERATOR)[1], key) == "deposit_wrong_content"
    assert reason(signed_boc(key, jw=OPERATOR)[1], key) == "deposit_wrong_content"
    assert reason(signed_boc(key, extra=1)[1], key) == "deposit_wrong_content"
    assert reason(good, key, customer=OPERATOR) == "deposit_wrong_wallet"
    # The wallet sets valid_until to "forever" (like Tonkeeper) - the expiry is taken from query_id
    assert reason(good, key, now=NOW + SIGNED_TTL) == "deposit_expired"
    assert reason(signed_boc(key, valid_until=NOW - 1)[1], key) == "deposit_expired"
    assert reason(good, key, public_key=bytes(other.verify_key)) == "deposit_bad_signature"
    assert reason(good, key, public_key=None) == "deposit_no_public_key"
    with pytest.raises(DepositError):
        inspect_signed("!!!")


def test_query_id_carries_expiry():
    for exp in (NOW, NOW + SIGNED_TTL, 0xFFFFFFFF):
        q = make_query_id(exp)
        assert query_expires(q) == exp and q < 1 << 64


def test_relay_parts():
    key = SigningKey.generate()
    addr, boc = signed_boc(key)
    dest, body, init = relay_parts(boc)
    assert dest == addr and init is None and inspect_signed(boc).signing_hash   # the wallet is already created - no init


def test_relay_precheck():
    ok = dict(deal_status="accepted", escrow_state=STATE_AWAITING_DEPOSIT, wallet_seqno=3, signed_seqno=3,
              jetton_balance=AMOUNT, amount=AMOUNT, now=NOW, expires_at=NOW + 60)
    assert relay_precheck(**ok) is None
    assert relay_precheck(**{**ok, "jetton_balance": AMOUNT + 1}) is None          # extra funds on the wallet - no problem
    assert relay_precheck(**{**ok, "deal_status": "cancelled"}) == "not_awaiting"
    assert relay_precheck(**{**ok, "escrow_state": STATE_CANCELLED}) == "not_awaiting"
    assert relay_precheck(**{**ok, "wallet_seqno": 4}) == "stale_signature"
    assert relay_precheck(**{**ok, "jetton_balance": AMOUNT - 1}) == "no_funds"
    assert relay_precheck(**{**ok, "expires_at": NOW}) == "expired"


def test_send_mode_request():
    """The customer sends it themselves - 0.1 TON attached, the change goes to whoever paid the gas (here the customer)."""
    customer = Address("0:" + "33" * 32)
    req = build_deposit_request(amount=AMOUNT, escrow=ESCROW, customer=customer, customer_jetton_wallet=JW,
                                response=customer, network="testnet", now=NOW, value=SEND_DEPOSIT_VALUE)
    assert req["messages"][0]["amount"] == str(SEND_DEPOSIT_VALUE)
    body = Cell.one_from_boc(base64.b64decode(req["messages"][0]["payload"])).begin_parse()
    body.skip_bits(32 + 64)
    assert body.load_coins() == AMOUNT and body.load_address() == ESCROW and body.load_address() == customer
    assert SEND_DEPOSIT_VALUE > DEPOSIT_FORWARD_TON and TOPUP_NEED > SEND_DEPOSIT_VALUE


def test_faucet_transfer_without_forward():
    """A tUSDT transfer without a notification to the recipient (forward_ton = 0)."""
    body = jetton_transfer_body(5, ESCROW, OPERATOR, 7, forward_ton=0).begin_parse()
    body.skip_bits(32 + 64)
    body.load_coins(); body.load_address(); body.load_address()
    assert body.load_bit() == 0 and body.load_coins() == 0


def test_topup_precheck():
    ok = dict(deal_status="accepted", escrow_state=STATE_AWAITING_DEPOSIT, ton_balance=0, jetton_balance=AMOUNT,
              amount=AMOUNT)
    assert topup_precheck(**ok) is None
    assert topup_precheck(**{**ok, "deal_status": "cancelled"}) == "not_awaiting"
    assert topup_precheck(**{**ok, "escrow_state": STATE_CANCELLED}) == "not_awaiting"
    assert topup_precheck(**{**ok, "jetton_balance": AMOUNT - 1}) == "no_funds"
    assert topup_precheck(**{**ok, "ton_balance": TOPUP_NEED}) == "not_needed"
    assert topup_precheck(**{**ok, "ton_balance": TOPUP_NEED - 1}) is None

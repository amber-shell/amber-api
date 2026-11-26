"""ton_proof (app/ton_proof.py): a real signature passes, every forgery is rejected with a clear reason."""
import asyncio
import base64
import time

import pytest
from nacl.signing import SigningKey
from ton_core import (
    CONTRACT_CODES, Address, Cell, ContractVersion, NetworkGlobalID, PublicKey, StateInit, WalletV4Data, WalletV5Data,
)
from ton_core import WalletV5SubwalletID

from app.ton_proof import (
    CODE_WALLET_TG, ProofInput, TonProofError, build_message, signing_digest, verify_ton_proof,
)

DOMAIN = "amber-shell-dev.vercel.app"
NOW = 1_800_000_000


def make_wallet(version: str, key: SigningKey):
    pub = PublicKey(bytes(key.verify_key))
    code = Cell.one_from_boc(CONTRACT_CODES[ContractVersion.WalletV5R1 if version == "v5" else ContractVersion.WalletV4R2])
    if version == "v5":
        sub = WalletV5SubwalletID(network=NetworkGlobalID.TESTNET)
        data = WalletV5Data(public_key=pub, subwallet_id=sub).serialize()
    else:
        data = WalletV4Data(public_key=pub).serialize()
    state_cell = StateInit(code=code, data=data).serialize()
    address = Address((0, state_cell.hash))
    return address, base64.b64encode(state_cell.to_boc()).decode()


def make_proof(key: SigningKey, version="v5", *, domain=DOMAIN, ts=NOW, payload="abc123", network="-3", **override):
    address, state_init = make_wallet(version, key)
    msg = build_message(0, address.hash_part, domain, ts, payload)
    signature = base64.b64encode(key.sign(signing_digest(msg)).signature).decode()
    fields = dict(address=address.to_str(is_user_friendly=False), network=network, timestamp=ts, domain_value=domain,
                  domain_length=len(domain.encode()), signature_b64=signature, payload=payload,
                  state_init_b64=state_init, public_key_hex=bytes(key.verify_key).hex())
    fields.update(override)
    return ProofInput(**fields)


def run(p, **kw):
    return asyncio.run(verify_ton_proof(p, expected_network=kw.pop("net", "testnet"), allowed_domains={DOMAIN},
                                        now=kw.pop("now", NOW), **kw))


@pytest.mark.parametrize("version", ["v5", "v4"])
def test_valid_proof(version):
    key = SigningKey.generate()
    p = make_proof(key, version)
    assert run(p).to_str(is_user_friendly=False) == p.address


def test_wallet_tg_hash_matches_docs():
    assert CODE_WALLET_TG.hex() == "9149ae51c1e4689710cebf7830297b16acfbadb363a920a537893e7ffeeca768"


def reason(p, **kw):
    with pytest.raises(TonProofError) as e:
        run(p, **kw)
    return str(e.value)


def test_rejections():
    key, other = SigningKey.generate(), SigningKey.generate()
    good = make_proof(key)
    assert reason(make_proof(key, network="-239")) == "wrong_network"
    assert reason(good, net="mainnet") == "wrong_network"
    assert reason(make_proof(key, domain="evil.example")) == "wrong_domain"
    assert reason(make_proof(key, domain_length=5)) == "wrong_domain"
    assert reason(make_proof(key, ts=NOW - 601)) == "expired"
    assert reason(make_proof(key, ts=NOW + 601)) == "expired"
    assert run(make_proof(key, ts=NOW - 599))   # within the window
    assert reason(make_proof(key, public_key_hex=bytes(other.verify_key).hex())) == "key_mismatch"
    # signed with another key
    forged = make_proof(other)
    assert reason(ProofInput(**{**good.__dict__, "signature_b64": forged.signature_b64})) == "bad_signature"
    # payload changed after signing (own code substituted)
    assert reason(ProofInput(**{**good.__dict__, "payload": "zzz"})) == "bad_signature"
    # a foreign address with this state_init (a copied address cannot be bound)
    stranger = Address((0, b"\x11" * 32)).to_str(is_user_friendly=False)
    assert reason(ProofInput(**{**good.__dict__, "address": stranger})) == "address_mismatch"
    assert reason(ProofInput(**{**good.__dict__, "state_init_b64": "!!!"})) == "bad_state_init"


def test_unknown_wallet_code_rejected():
    key = SigningKey.generate()
    code = Cell.one_from_boc(CONTRACT_CODES[ContractVersion.WalletV3R1])
    data = WalletV4Data(public_key=PublicKey(bytes(key.verify_key))).serialize()
    cell = StateInit(code=code, data=data).serialize()
    addr = Address((0, cell.hash))
    msg = build_message(0, addr.hash_part, DOMAIN, NOW, "p")
    p = ProofInput(address=addr.to_str(is_user_friendly=False), network="-3", timestamp=NOW, domain_value=DOMAIN,
                   domain_length=len(DOMAIN), signature_b64=base64.b64encode(key.sign(signing_digest(msg)).signature).decode(),
                   payload="p", state_init_b64=base64.b64encode(cell.to_boc()).decode())
    assert reason(p) == "unsupported_wallet"


def test_wallet_tg_uses_getter():
    key = SigningKey.generate()
    tg_code = Cell.one_from_boc(CONTRACT_CODES[ContractVersion.WalletTg])
    cell = StateInit(code=tg_code, data=Cell.empty()).serialize()
    addr = Address((0, cell.hash))
    msg = build_message(0, addr.hash_part, DOMAIN, NOW, "p")
    p = ProofInput(address=addr.to_str(is_user_friendly=False), network="-3", timestamp=NOW, domain_value=DOMAIN,
                   domain_length=len(DOMAIN), signature_b64=base64.b64encode(key.sign(signing_digest(msg)).signature).decode(),
                   payload="p", state_init_b64=base64.b64encode(cell.to_boc()).decode())
    assert reason(p) == "unsupported_wallet"          # without a network "reader" - not accepted

    async def getter(address):
        assert address.hash_part == cell.hash
        return bytes(key.verify_key)
    assert run(p, tg_public_key_getter=getter).hash_part == cell.hash

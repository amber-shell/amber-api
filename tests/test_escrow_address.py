"""Golden test: Python packs the escrow initial data and computes the address EXACTLY as Acton does.

Golden values were obtained with:
    docker compose run --rm -T -w /workspace/escrow acton script scripts/golden-address.tolk
Data sets A-D here and in blockchain/escrow/scripts/golden-address.tolk must match. The contract changed ->
rebuild, rerun the script, update the golden values and ESCROW_CODE_HASH (and understand why the addresses changed).

Run (PowerShell, from the repository root):
    docker compose run --rm backend python -m pytest -q
"""
import pytest
from ton_core import Address

from app.chain.escrow_contract import (
    ESCROW_CODE_HASH,
    ESCROW_VERSIONS,
    V2,
    V3,
    escrow_code as _escrow_code,
    set_operator_body,
    version_by_code_hash,
    EscrowInit,
    build_data,
    cancel_body,
    confirm_deposit_body,
    return_to_customer_body,
    retry_transfer_body,
    deal_id_from_uuid,
    escrow_address,
    escrow_code,
    extend_emergency_body,
    init_escrow_body,
    refund_body,
    release_body,
    terms_hash_from_hex,
    withdraw_ton_body,
)
from app.chain.escrow_reader import STATE_CANCELLED

CUSTOMER = Address("kQD4vuNPHDN_vuU4haB0rHzKL8YmAykIQgmTZcPjJXbSNOm_")
EXECUTOR = Address("kQAZrIonpqUuEltpD2b0trq6ggYayAFQLr19KnaCbtW_KAnr")
FEE_WALLET = Address("kQAqjJHDKsY1rXSQC-pu6nBTWtqlZGeUkoIlmzXuS0yUJg4J")
ARBITER = Address("kQDOmgP5nLeWnCIGF7m_zxsDxxSWnQh5YjNjoRqjJV3N5iIl")
MINTER = Address("kQDtiEmltj3K-4wetEB8kLLYLCTaPwlsIIEXg2-v93t346XY")
ZEROS = Address("0:" + "0" * 64)
ONES = Address("0:" + "f" * 64)
MASTER = Address("-1:" + "5" * 64)

CASES = {
    # A - a regular deal, as at deploy on "Accept response"
    "A": (
        EscrowInit(
            deal_id=0x3F2A9C1E7B4D4E0F9A8B6C5D4E3F2A1B,
            fee_bps=100, version=V2,
            emergency_at=1798761600,
            amount=900_000_000,
            terms_hash=0x9A8862D2EDB671C3B753AF7186AFD09A973AD88A7089AE223811D56E9CF048C4,
            customer=CUSTOMER, executor=EXECUTOR, fee_wallet=FEE_WALLET,
            operator=CUSTOMER, arbiter=ARBITER, jetton_minter=MINTER,
        ),
        "0:ccb111bc3aaaf9a5ef4c3f08d162334fce391a1242465e4d8b500e19521ebc57",
        "416dc5d87961134b5c5c4b29fd4b8ab96f903c97e91c1fbb808c41de0a3223c5",
    ),
    # B - minimal values
    "B": (
        EscrowInit(
            deal_id=0, fee_bps=0, version=V2, emergency_at=0, amount=1, terms_hash=0,
            customer=ZEROS, executor=ZEROS, fee_wallet=ZEROS,
            operator=ZEROS, arbiter=ZEROS, jetton_minter=ZEROS,
        ),
        "0:544b49242842a7138782a8746f7b864bce9f9a7c0d5e4229a021dbd6ef554d32",
        "ac37c4f3e277bdec7358adf42171c078a3b27cff6486aa3f158982201d8460f5",
    ),
    # C - maximum values + a masterchain address (workchain -1)
    "C": (
        EscrowInit(
            deal_id=(1 << 128) - 1, fee_bps=1000, version=V2, emergency_at=(1 << 32) - 1,
            amount=(1 << 120) - 1, terms_hash=(1 << 256) - 1,
            customer=ONES, executor=ONES, fee_wallet=MASTER,
            operator=MASTER, arbiter=ONES, jetton_minter=ONES,
        ),
        "0:153db38ea70fc0a146a9046b8552fb2ecc2452165dffe52a37da9867429fa9d6",
        "f2c7670447f934d04ce88c4e0d8f4a1641fbe7ecbba4a0bafeb87594a42af4c0",
    ),
    # D - fields that are empty at deploy are filled (state, flags, jettonWallet)
    "D": (
        EscrowInit(
            deal_id=4, fee_bps=250, version=V2, emergency_at=1800000000, amount=123456789,
            terms_hash=0x0102030405060708090A0B0C0D0E0F101112131415161718191A1B1C1D1E1F20,
            customer=EXECUTOR, executor=FEE_WALLET, fee_wallet=CUSTOMER,
            operator=ARBITER, arbiter=MINTER, jetton_minter=EXECUTOR,
            state=STATE_CANCELLED, failed_transfers=7, jetton_wallet=MINTER,
        ),
        "0:688a5579ffab61389a094afddf5dbb838b3ee7c5d8446c95c899657f80c54bf6",
        "c46388389fb4d8f6cdf7b031cd12deb24cc6917f852857ef5d2dde75ddd45768",
    ),
}


# Operator command bodies (MSG lines from golden-address.tolk)
MESSAGES = {
    "InitEscrow": (init_escrow_body(0), "2d29664db5b29c90e4e519f7aa825a3c61be691d90f5078fe9dfa142db1c338c"),
    "InitEscrow_max": (init_escrow_body((1 << 64) - 1), "c05819013bf7dfef009a592430475669b3343ec7037de4139713860789ada546"),
    "Release": (release_body(1), "5c7e84f7756ba16111803af0a8e856cc9662e9e2fd8f902fe205a72edf35fdad"),
    "Refund": (refund_body(2), "e36bad2498ae94a248d4e45e24daf434f82869ee6b79ce85ef3ddcf5da5e7985"),
    "Cancel": (cancel_body(3), "dd52658ecc2815a8df71b26f84156019cfbe28888446bd3a9355687ce7e18fcd"),
    "WithdrawTon": (withdraw_ton_body(4), "560247a748eb31e792a099c502edcf9173ce6062af5bd8c11e89888a28a04572"),
    "ExtendEmergency": (extend_emergency_body(5, 1800000000), "cf9cbac50488188f75cfb79c4c8d4f3c870ed05497ace7a09b92c289f60ac6e1"),
    "ExtendEmergency_max": (extend_emergency_body(6, (1 << 32) - 1), "eb072ae9b046ee535c750eb71fbf4f5296636c6aabd06959ecda40a935a6a7da"),
    # Emergency commands
    "ConfirmDeposit": (confirm_deposit_body(7), "5fcc2b92cc9aa69df83f21a1325cfa6b8a4b00cc612e75571e1048819c9e4ee3"),
    "ReturnToCustomer": (return_to_customer_body(8, 900000000), "28b7bb8af28aace66fb541340f5e36b13b5b952812493544b0490285fda78348"),
    "ReturnToCustomer_small": (return_to_customer_body(9, 1), "13389b30dfa6d26c971c7cc56fece924138842567acc1dc1017b6fc4c670141e"),
    "ReturnToCustomer_max": (return_to_customer_body(10, (1 << 120) - 1), "0d0458268b201dc5c59c2233cc6e368d06e99e152c2ecee2e55e23af11abc17f"),
    "RetryTransfer_payout": (retry_transfer_body(11, 1), "72f207823b940d5d22fbc568d09f7c9bbebeb5d9db9086d29fc60ac7ac87ffde"),
    "RetryTransfer_fee": (retry_transfer_body(12, 2), "f984bf9e3223b6f0611c746271c6c20895bd51771b71131dab6af446b42d5be7"),
    "RetryTransfer_refund": (retry_transfer_body(13, 3), "3646f2bfdb839c92a5b58b0012e0608a91dbc23ad666e3c5c8d9f77b348c7b0a"),
}


@pytest.mark.parametrize("name", sorted(MESSAGES))
def test_message_body_matches_acton(name):
    body, body_hash = MESSAGES[name]
    assert body.hash.hex() == body_hash


def test_message_out_of_range_rejected():
    with pytest.raises(ValueError):
        release_body(1 << 64)
    with pytest.raises(ValueError):
        extend_emergency_body(1, 1 << 32)
    with pytest.raises(ValueError):
        return_to_customer_body(1, 0)          # the contract rejects a zero amount (InvalidParams)
    with pytest.raises(ValueError):
        return_to_customer_body(1, 1 << 120)
    with pytest.raises(ValueError):
        retry_transfer_body(1, 4)


def test_code_hashes_of_all_versions():
    assert escrow_code().hash.hex().upper() == ESCROW_CODE_HASH
    for version, code_hash in ESCROW_VERSIONS.items():
        assert _escrow_code(version).hash.hex().upper() == code_hash
        assert version_by_code_hash(code_hash.lower()) == version
    assert version_by_code_hash("00" * 32) is None


@pytest.mark.parametrize("name", sorted(CASES))
def test_data_cell_matches_acton(name):
    init, _, data_hash = CASES[name]
    assert build_data(init).hash.hex() == data_hash


@pytest.mark.parametrize("name", sorted(CASES))
def test_address_matches_acton(name):
    init, address, _ = CASES[name]
    assert escrow_address(init).to_str(is_user_friendly=False) == address


def test_different_deal_id_gives_different_address():
    init = CASES["A"][0]
    other = EscrowInit(**{**init.__dict__, "deal_id": init.deal_id + 1})
    assert escrow_address(init) != escrow_address(other)


def test_conversions_from_db_values():
    assert deal_id_from_uuid("00000000-0000-0000-0000-000000000004") == 4
    assert deal_id_from_uuid("3f2a9c1e-7b4d-4e0f-9a8b-6c5d4e3f2a1b") == CASES["A"][0].deal_id
    assert terms_hash_from_hex("9a8862d2edb671c3b753af7186afd09a973ad88a7089ae223811d56e9cf048c4") == CASES["A"][0].terms_hash
    with pytest.raises(ValueError):
        terms_hash_from_hex("abc")


@pytest.mark.parametrize("field, value", [
    ("deal_id", 1 << 128),
    ("fee_bps", 1 << 16),
    ("emergency_at", 1 << 32),
    ("emergency_at", -1),
    ("amount", 1 << 120),
    ("amount", 1.5),
    ("terms_hash", 1 << 256),
])
def test_out_of_range_values_are_rejected(field, value):
    with pytest.raises(ValueError):
        EscrowInit(**{**CASES["A"][0].__dict__, field: value})


def test_check_deployable():
    CASES["A"][0].check_deployable()  # a regular deal - can be deployed
    with pytest.raises(ValueError):
        CASES["D"][0].check_deployable()  # not the initial state
    with pytest.raises(ValueError):
        EscrowInit(**{**CASES["A"][0].__dict__, "fee_bps": 1001}).check_deployable()
    with pytest.raises(ValueError):
        EscrowInit(**{**CASES["A"][0].__dict__, "amount": 0}).check_deployable()


# ---------------------------------------------------------------------------------------------------------------
# v3 (0.3.0): exact fee, emergency deadline cap, SetOperator. Golden values - golden-address.tolk.

CASES_V3 = {
    # A - executor 900, fee 9, deposit 909
    "A": (
        EscrowInit(
            deal_id=0x3F2A9C1E7B4D4E0F9A8B6C5D4E3F2A1B, version=V3,
            emergency_at=1798761600, amount=909_000_000, fee=9_000_000,
            terms_hash=0x9A8862D2EDB671C3B753AF7186AFD09A973AD88A7089AE223811D56E9CF048C4,
            customer=CUSTOMER, executor=EXECUTOR, fee_wallet=FEE_WALLET,
            operator=CUSTOMER, arbiter=ARBITER, jetton_minter=MINTER,
        ),
        "0:2958b56462ba1da693ce3375fd78c2c2c713223184ace4021219bf8e45013e5e",
        "72a9d657d590a14fc3de6ce0feac06410c2e3b4e70e1edd87269bb31caa59d87",
    ),
    "B": (
        EscrowInit(
            deal_id=0, version=V3, emergency_at=0, amount=1, fee=0, terms_hash=0,
            customer=ZEROS, executor=ZEROS, fee_wallet=ZEROS,
            operator=ZEROS, arbiter=ZEROS, jetton_minter=ZEROS,
        ),
        "0:fc22f75f36072a1a69927b8d4c12e2417a42f476be97af0d36c0c1b5bdc147ad",
        "55a9021a7112939100410f228b1750068608720a2b8c06e965d42174d04ad37e",
    ),
    # C - maximums of all fields (including the fee and the cap) + masterchain
    "C": (
        EscrowInit(
            deal_id=(1 << 128) - 1, version=V3, emergency_at=(1 << 32) - 1, emergency_cap=(1 << 32) - 1,
            amount=(1 << 120) - 1, fee=(1 << 120) - 1, terms_hash=(1 << 256) - 1,
            customer=ONES, executor=ONES, fee_wallet=MASTER,
            operator=MASTER, arbiter=ONES, jetton_minter=ONES,
        ),
        "0:f44872973bb4730f49bf687ff93fd9b55c363c8413aabc1646b9470623bdf073",
        "ee1fa6685f79ed7ec19603e35ec469c284c3a8f05d61e0cd86f085712103351c",
    ),
    # D - fields that are empty at deploy are filled (state, flags, jettonWallet, cap)
    "D": (
        EscrowInit(
            deal_id=4, version=V3, emergency_at=1800000000, emergency_cap=1831536000,
            amount=123456789, fee=1234567,
            terms_hash=0x0102030405060708090A0B0C0D0E0F101112131415161718191A1B1C1D1E1F20,
            customer=EXECUTOR, executor=FEE_WALLET, fee_wallet=CUSTOMER,
            operator=ARBITER, arbiter=MINTER, jetton_minter=EXECUTOR,
            state=STATE_CANCELLED, failed_transfers=7, jetton_wallet=MINTER,
        ),
        "0:243fbf8f013b4d8a3c42fce9b18985b0ee193290703904124505c8604557f641",
        "dc942c108ce8eda7efdfa1d6b133fa9da8900636b7678391be2fb8463b73774f",
    ),
}

MESSAGES_V3 = {
    "SetOperator": (set_operator_body(14, ARBITER), "b308c353d630ffd9d8a94f70133f1c10297c31d28f25eb17bc9e7b44da526701"),
    "SetOperator_master": (set_operator_body((1 << 64) - 1, MASTER),
                           "ffff5614809302273d6135178cc3a42bf8aec7aa508f3ddcf6c46efe08b55821"),
}


@pytest.mark.parametrize("name", sorted(CASES_V3))
def test_v3_data_cell_matches_acton(name):
    init, _, data_hash = CASES_V3[name]
    assert build_data(init).hash.hex() == data_hash


@pytest.mark.parametrize("name", sorted(CASES_V3))
def test_v3_address_matches_acton(name):
    init, address, _ = CASES_V3[name]
    assert escrow_address(init).to_str(is_user_friendly=False) == address


@pytest.mark.parametrize("name", sorted(MESSAGES_V3))
def test_v3_message_body_matches_acton(name):
    body, body_hash = MESSAGES_V3[name]
    assert body.hash.hex() == body_hash


def test_v3_same_deal_different_version_gives_different_address():
    v3 = CASES_V3["A"][0]
    v2 = EscrowInit(**{**v3.__dict__, "version": V2, "fee": 0, "fee_bps": 100})
    assert escrow_address(v2) != escrow_address(v3)


def test_v3_fee_is_exact():
    init = CASES_V3["A"][0]
    assert init.fee_amount == 9_000_000 and init.payout_amount == 900_000_000
    v2 = CASES["A"][0]
    assert v2.fee_amount == 9_000_000 and v2.payout_amount == 891_000_000


def test_v3_fields_of_the_other_version_are_rejected():
    base = CASES_V3["A"][0].__dict__
    with pytest.raises(ValueError):
        EscrowInit(**{**base, "fee_bps": 100})                       # v3 has no percentage
    with pytest.raises(ValueError):
        EscrowInit(**{**CASES["A"][0].__dict__, "fee": 1})           # v2 has no exact amount
    with pytest.raises(ValueError):
        EscrowInit(**{**CASES["A"][0].__dict__, "emergency_cap": 1})
    with pytest.raises(ValueError):
        EscrowInit(**{**base, "version": "9.9.9"})
    with pytest.raises(ValueError):
        EscrowInit(**{**base, "fee": 1 << 120})


def test_v3_check_deployable():
    CASES_V3["A"][0].check_deployable()
    base = CASES_V3["A"][0].__dict__
    EscrowInit(**{**base, "fee": 90_900_000}).check_deployable()      # exactly 10 % of the deposit - allowed
    with pytest.raises(ValueError):
        EscrowInit(**{**base, "fee": 90_900_001}).check_deployable()  # more than 10 % - the contract refuses
    with pytest.raises(ValueError):
        EscrowInit(**{**base, "emergency_cap": 1}).check_deployable()  # the contract sets the cap


def test_v3_set_operator_rejects_non_address():
    with pytest.raises(ValueError):
        set_operator_body(1, "EQ...")
    with pytest.raises(ValueError):
        set_operator_body(1 << 64, ARBITER)
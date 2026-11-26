"""Link "deal in the database -> escrow initial data": without a DB or network."""
import uuid
from decimal import Decimal

import pytest
from ton_core import Address

from app.chain import testnet
from app.chain.deal_escrow import (
    DealEscrowError,
    dev_wallet_fallback,
    escrow_init_for_deal,
    DEPOSIT_WINDOW,
    initial_emergency_at,
    prepare_escrow,
)
from app.chain.escrow_contract import deal_id_from_uuid, escrow_address
from app.models import Deal

TERMS = "9a8862d2edb671c3b753af7186afd09a973ad88a7089ae223811d56e9cf048c4"


def make_deal(**kw) -> Deal:
    fields = dict(
        id=str(uuid.uuid4()), amount=Decimal("900"), fee_bps=100, work_days=7, terms_hash=TERMS,
        customer_wallet=dev_wallet_fallback("customer"), executor_wallet=dev_wallet_fallback("executor"),
    )
    fields.update(kw)
    return Deal(**fields)


def test_prepare_escrow_matches_worker_init():
    deal = make_deal()
    addr = prepare_escrow(deal, now=1_800_000_000)
    init = escrow_init_for_deal(deal)  # the worker builds it the same way before the deploy
    assert escrow_address(init) == Address(addr)
    assert deal.emergency_at == 1_800_000_000 + DEPOSIT_WINDOW + (7 + 30) * 86400
    assert init.deal_id == deal_id_from_uuid(deal.id)
    assert init.amount == 900_000_000
    assert init.customer == testnet.DEPLOYER and init.executor == testnet.EXECUTOR
    assert init.operator == testnet.OPERATOR  # testnet by default, no key needed


def test_fractional_amount_to_units():
    deal = make_deal(amount=Decimal("12.345678"))
    prepare_escrow(deal, now=1_800_000_000)
    assert escrow_init_for_deal(deal).amount == 12_345_678


def test_initial_emergency_at():
    assert initial_emergency_at(1, now=100) == 100 + DEPOSIT_WINDOW + 31 * 86400
    assert DEPOSIT_WINDOW == 12 * 3600 + 15 * 60


@pytest.mark.parametrize("field, value, error", [
    ("customer_wallet", None, "customer_wallet_required"),
    ("executor_wallet", "", "executor_wallet_required"),
    ("customer_wallet", "not-an-address", "customer_wallet_invalid"),
])
def test_bad_wallets(field, value, error):
    deal = make_deal(**{field: value})
    with pytest.raises(DealEscrowError, match=error):
        prepare_escrow(deal, now=1_800_000_000)


def test_emergency_at_required():
    with pytest.raises(DealEscrowError, match="emergency_at_missing"):
        escrow_init_for_deal(make_deal())


# ---------------------------------------------------------------------------------------------------------------
# v3.3: new escrows - v3 with an exact fee; already created v2 ones - the old way

def test_v3_fee_on_top_deal():
    """New deal: executor 100, fee 1, deposit 101 -> a v3 escrow with fee = 1 USDT, cap = deadline + one year."""
    from app.chain.escrow_contract import MAX_EMERGENCY_EXTENSION, V3
    deal = make_deal(amount=Decimal("101"), fee_amount=Decimal("1"))
    addr = prepare_escrow(deal, now=1_800_000_000)
    init = escrow_init_for_deal(deal)
    assert deal.escrow_version == V3 and init.version == V3
    assert (init.amount, init.fee, init.fee_bps, init.payout_amount) == (101_000_000, 1_000_000, 0, 100_000_000)
    assert init.emergency_cap == 0                                   # the contract sets the cap in the escrow itself
    assert deal.emergency_cap == deal.emergency_at + MAX_EMERGENCY_EXTENSION
    assert escrow_address(init) == Address(addr)


def test_v3_legacy_deal_on_new_escrow_keeps_old_math():
    """The deal was created before v3.3 (fee from the amount) and "Accept" came after: the v3 escrow repeats the old calculation."""
    deal = make_deal(amount=Decimal("900"))            # fee_amount = None
    prepare_escrow(deal, now=1_800_000_000)
    init = escrow_init_for_deal(deal)
    assert init.fee == 9_000_000 and init.payout_amount == 891_000_000


def test_v2_escrow_already_deployed_is_rebuilt_as_v2():
    """The escrow was created before v3.3 (escrow_version = NULL): the worker builds data as v2 - the address matches the old one."""
    from app.chain.escrow_contract import V2
    deal = make_deal(emergency_at=1_900_000_000)       # prepare_escrow already ran, escrow_version was not recorded
    init = escrow_init_for_deal(deal)
    assert init.version == V2 and init.fee_bps == 100 and init.fee == 0


def test_emergency_target_never_above_cap(monkeypatch):
    import asyncio
    asyncio.run(_emergency_target_never_above_cap(monkeypatch))


async def _emergency_target_never_above_cap(monkeypatch):
    """(SEC-14) The emergency deadline target is not above the cap; when it hits the cap - an incident for the owner."""
    from datetime import datetime
    from app.chain import deal_escrow
    raised = []

    async def fake_raise(db, kind, deal_id, details):
        raised.append((kind, details))
    import app.incidents
    monkeypatch.setattr(app.incidents, "raise_incident", fake_raise)

    class FakeResult:
        def first(self):
            return None

    class FakeDb:
        added = []
        async def execute(self, *_):
            return FakeResult()
        def add(self, obj):
            self.added.append(obj)

    deal = make_deal(emergency_at=1_800_000_000, emergency_cap=1_831_536_000, escrow_version="0.3.0")
    far = datetime(2028, 6, 1)                          # the deal deadline is far beyond the cap
    assert await deal_escrow.ensure_emergency(FakeDb(), deal, far) is True
    assert deal.emergency_target == 1_831_536_000
    assert raised and raised[0][0] == "emergency_cap_reached"
    raised.clear()
    near = datetime(2027, 2, 1)                         # within the cap - no alarm
    deal2 = make_deal(emergency_at=1_800_000_000, emergency_cap=1_831_536_000, escrow_version="0.3.0")
    await deal_escrow.ensure_emergency(FakeDb(), deal2, near)
    assert not raised and deal2.emergency_target < 1_831_536_000
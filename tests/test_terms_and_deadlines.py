"""Terms formats v1/v2/v3 and work deadline calculations (without a DB or network)."""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.deal_state import (
    WORK_STAGE_1D, WORK_STAGE_3D, WORK_STAGE_EXPIRED, WORK_STAGE_NONE,
    extend_work_deadline, reminder_stage, start_work_clock,
)
from app.models import Deal
from app.terms import TERMS_FORMAT_VERSION, canonical_terms, compute_terms_hash

BASE = dict(
    deal_id="1f0ab2ac-a75f-4754-aef4-971e75029a82",
    number=7,
    created_at=datetime(2026, 11, 10, 12, 0, 0),
    customer_id="123",
    title="Logo",
    description="Нарисовать логотип",
    acceptance_criteria=["3 варианта", "SVG"],
    amount="100",
    fee_bps=100,
    work_days=3,
)

# Exactly what canonical_terms produced for format 1. If this test fails, old fingerprints are broken.
V1_EXPECTED = {
    "v": 1,
    "deal_id": "1f0ab2ac-a75f-4754-aef4-971e75029a82",
    "number": "AS-2026-000007",
    "created_at": "2026-11-10T12:00:00Z",
    "customer_telegram_id": "123",
    "title": "Logo",
    "description": "Нарисовать логотип",
    "acceptance_criteria": ["3 варианта", "SVG"],
    "currency": "USDT",
    "amount_units": "100000000",
    "fee_bps": 100,
    "work_days": 3,
}


def test_current_version_is_7():
    assert TERMS_FORMAT_VERSION == 7


def test_v1_format_unchanged():
    terms = canonical_terms(**BASE, version=1)
    assert terms == V1_EXPECTED
    # the delivery form does not take part in format 1, even if passed
    assert canonical_terms(**BASE, delivery_fields=["Ссылка"], version=1) == V1_EXPECTED


def test_v2_includes_delivery_fields():
    terms = canonical_terms(**BASE, delivery_fields=["Ссылка на макет", "Исходники"], version=2)
    assert terms["v"] == 2
    assert terms["delivery_fields"] == ["Ссылка на макет", "Исходники"]
    # without fields - an empty list (the key is always present: "no fields" is also a term)
    assert canonical_terms(**BASE, version=2)["delivery_fields"] == []


def test_delivery_fields_change_hash():
    a = compute_terms_hash(canonical_terms(**BASE, delivery_fields=["A"], version=2))
    b = compute_terms_hash(canonical_terms(**BASE, delivery_fields=["B"], version=2))
    c = compute_terms_hash(canonical_terms(**BASE, delivery_fields=["A", "B"], version=2))
    assert len({a, b, c}) == 3


def test_unknown_version():
    with pytest.raises(ValueError):
        canonical_terms(**BASE, version=8)


def test_v2_format_unchanged():
    """Format 2 literally: format 1 + the delivery form. New v3 arguments do not affect it."""
    expected = {**V1_EXPECTED, "v": 2, "delivery_fields": ["A"]}
    assert canonical_terms(**BASE, delivery_fields=["A"], version=2) == expected
    assert canonical_terms(**BASE, delivery_fields=["A"], version=2, created_by="executor", creator_id="9") == expected


def test_v3_creator():
    """GROW-01: instead of the customer ID - who created it and their ID; the creator's role changes the fingerprint."""
    base = {k: v for k, v in BASE.items() if k != "customer_id"}
    c = canonical_terms(**base, delivery_fields=["A"], version=3, created_by="customer", creator_id="123")
    e = canonical_terms(**base, delivery_fields=["A"], version=3, created_by="executor", creator_id="123")
    assert c["v"] == 3 and "customer_telegram_id" not in c
    assert c["created_by"] == "customer" and c["creator_telegram_id"] == "123"
    assert e["created_by"] == "executor"
    assert compute_terms_hash(c) != compute_terms_hash(e)
    with pytest.raises(ValueError):
        canonical_terms(**base, version=3, created_by="arbiter", creator_id="1")


NOW = datetime(2026, 11, 12, 12, 0, 0)


@pytest.mark.parametrize("left, stage", [
    (timedelta(days=10), WORK_STAGE_NONE),
    (timedelta(days=3, seconds=1), WORK_STAGE_NONE),
    (timedelta(days=3), WORK_STAGE_3D),
    (timedelta(days=1, seconds=1), WORK_STAGE_3D),
    (timedelta(days=1), WORK_STAGE_1D),
    (timedelta(seconds=1), WORK_STAGE_1D),
    (timedelta(0), WORK_STAGE_EXPIRED),
    (timedelta(days=-5), WORK_STAGE_EXPIRED),
])
def test_reminder_stage(left, stage):
    assert reminder_stage(NOW + left, NOW) == stage


def test_start_work_clock():
    deal = Deal(work_days=10)
    start_work_clock(deal, NOW)
    assert deal.work_deadline == NOW + timedelta(days=10)
    assert deal.work_reminder_stage == WORK_STAGE_NONE
    # 1-day deadline: "less than a day" is already due at start - it is not sent right after "you can start"
    short = Deal(work_days=1)
    start_work_clock(short, NOW)
    assert short.work_reminder_stage == WORK_STAGE_1D


def test_extend_before_deadline_adds_to_deadline():
    deal = Deal(work_days=10, work_deadline=NOW + timedelta(days=2), work_reminder_stage=WORK_STAGE_3D)
    new = extend_work_deadline(deal, 5, NOW)
    assert new == NOW + timedelta(days=7)
    assert deal.work_reminder_stage == WORK_STAGE_NONE   # "3 days before" etc. reminders will fire again


def test_extend_after_deadline_counts_from_now():
    deal = Deal(work_days=10, work_deadline=NOW - timedelta(days=2), work_reminder_stage=WORK_STAGE_EXPIRED)
    new = extend_work_deadline(deal, 3, NOW)
    assert new == NOW + timedelta(days=3)
    assert deal.work_reminder_stage == WORK_STAGE_3D     # "less than 3 days" is already due - not sent right away


def test_extend_without_deadline():
    # deals funded before work deadlines existed have no deadline - count from "now"
    deal = Deal(work_days=10, work_deadline=None)
    assert extend_work_deadline(deal, 4, NOW) == NOW + timedelta(days=4)


def test_v3_format_unchanged_by_attachment():
    """Format 3 knows nothing about the file: the attachment argument does not affect it."""
    base = {k: v for k, v in BASE.items() if k != "customer_id"}
    a = canonical_terms(**base, version=3, created_by="customer", creator_id="1")
    b = canonical_terms(**base, version=3, created_by="customer", creator_id="1",
                        attachment={"name": "x.pdf", "size": 1, "sha256": "00" * 32})
    assert a == b and "attachment" not in a


def test_v4_attachment():
    """Spec as a file: the file name, size and fingerprint are part of the terms; another file - another terms fingerprint."""
    base = {k: v for k, v in BASE.items() if k != "customer_id"}
    kw = dict(version=4, created_by="executor", creator_id="1")
    none = canonical_terms(**base, **kw)
    assert none["attachment"] is None
    f1 = canonical_terms(**base, **kw, attachment={"name": "tz.pdf", "size": 10, "sha256": "aa" * 32, "file_id": "X"})
    f2 = canonical_terms(**base, **kw, attachment={"name": "tz.pdf", "size": 10, "sha256": "bb" * 32})
    assert f1["attachment"] == {"name": "tz.pdf", "size": 10, "sha256": "aa" * 32}   # file_id is not part of the terms
    assert len({compute_terms_hash(none), compute_terms_hash(f1), compute_terms_hash(f2)}) == 3


def test_v4_format_unchanged_by_fee_amount():
    """Format 4 knows nothing about the exact fee: the fee_amount argument does not affect it."""
    base = {k: v for k, v in BASE.items() if k != "customer_id"}
    kw = dict(version=4, created_by="customer", creator_id="1")
    assert canonical_terms(**base, **kw) == canonical_terms(**base, **kw, fee_amount=Decimal("1"))


def test_v5_fee_on_top():
    """MON-01 / contract v3: the terms contain all three amounts - deposit, exact fee, executor payout."""
    base = {k: v for k, v in BASE.items() if k not in ("customer_id", "amount")}
    kw = dict(version=5, created_by="customer", creator_id="1")
    t = canonical_terms(**base, **kw, amount=Decimal("37.37"), fee_amount=Decimal("0.37"))
    assert t["v"] == 5
    assert (t["amount_units"], t["fee_units"], t["payout_units"]) == ("37370000", "370000", "37000000")
    other = canonical_terms(**base, **kw, amount=Decimal("37.37"), fee_amount=Decimal("0.38"))
    assert compute_terms_hash(t) != compute_terms_hash(other)
    with pytest.raises(ValueError):
        canonical_terms(**base, **kw, amount=Decimal("37.37"))      # in format 5 the fee is required


def test_money_fee_on_top_and_legacy():
    from app.money import MoneyError, deal_money, fee_on_top
    assert fee_on_top(Decimal("100"), 100) == Decimal("1")
    assert fee_on_top(Decimal("37"), 100) == Decimal("0.37")
    assert fee_on_top(Decimal("1234"), 100) == Decimal("12.34")
    with pytest.raises(MoneyError):
        fee_on_top(Decimal("37.5"), 100)                              # the executor amount must be whole
    # new deal: deposit 101, fee 1, exactly 100 to the executor
    assert deal_money(Deal(amount=Decimal("101"), fee_bps=100, fee_amount=Decimal("1"))) == (101_000_000, 1_000_000, 100_000_000)
    # old deal: fee from the amount
    assert deal_money(Deal(amount=Decimal("900"), fee_bps=100, fee_amount=None)) == (900_000_000, 9_000_000, 891_000_000)

def test_start_deadline_24h_and_stages():
    """Start deadline: 24 h from "Funded", reminder 6 h before, then - "passed"."""
    from app.deal_state import START_STAGE_EXPIRED, START_STAGE_NONE, START_STAGE_REMINDED, start_stage
    deal = Deal(work_days=10)
    start_work_clock(deal, NOW)
    assert deal.start_deadline == NOW + timedelta(hours=24) and deal.start_reminder_stage == START_STAGE_NONE
    assert start_stage(deal.start_deadline, NOW + timedelta(hours=17)) == START_STAGE_NONE
    assert start_stage(deal.start_deadline, NOW + timedelta(hours=18)) == START_STAGE_REMINDED
    assert start_stage(deal.start_deadline, NOW + timedelta(hours=24)) == START_STAGE_EXPIRED

def test_v5_unchanged_by_brief_and_v6_includes_it():
    """Service by link: format 5 knows nothing about the client's description; in format 6 it is part of the terms (empty - "")."""
    base = {k: v for k, v in BASE.items() if k not in ("customer_id", "amount")}
    kw = dict(created_by="executor", creator_id="1", amount=Decimal("50.5"), fee_amount=Decimal("0.5"))
    v5 = canonical_terms(**base, **kw, version=5)
    assert v5 == canonical_terms(**base, **kw, version=5, customer_brief="10 минут видео")
    assert "customer_brief" not in v5
    empty = canonical_terms(**base, **kw, version=6)
    brief = canonical_terms(**base, **kw, version=6, customer_brief="10 минут видео")
    assert empty["customer_brief"] == "" and brief["customer_brief"] == "10 минут видео"
    assert {k: v for k, v in empty.items() if k not in ("v", "customer_brief")} ==         {k: v for k, v in v5.items() if k != "v"}
    assert compute_terms_hash(empty) != compute_terms_hash(brief)


def test_v6_unchanged_by_customer_file_and_v7_includes_it():
    """The client's file for the order: format 6 knows nothing about it (v6 deals already exist), in format 7 it is part of
    the terms."""
    base = {k: v for k, v in BASE.items() if k not in ("customer_id", "amount")}
    kw = dict(created_by="executor", creator_id="1", amount=Decimal("50.5"), fee_amount=Decimal("0.5"),
              customer_brief="Нужно")
    f = {"name": "tz.pdf", "size": 5, "sha256": "cd" * 32, "file_id": "X"}
    v6 = canonical_terms(**base, **kw, version=6)
    assert v6 == canonical_terms(**base, **kw, version=6, customer_attachment=f)
    none = canonical_terms(**base, **kw, version=7)
    with_f = canonical_terms(**base, **kw, version=7, customer_attachment=f)
    assert none["customer_attachment"] is None
    assert with_f["customer_attachment"] == {"name": "tz.pdf", "size": 5, "sha256": "cd" * 32}   # without file_id
    assert compute_terms_hash(none) != compute_terms_hash(with_f)

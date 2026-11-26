"""Watcher rules: what to do with money in the escrow USDT wallet. Pure functions, no network or database."""
import pytest

from app import watcher
from app.chain.escrow_reader import (
    FAILED_FEE, FAILED_PAYOUT, FAILED_REFUND, STATE_CANCELLED, STATE_REFUNDED, STATE_RELEASED,
)

AMOUNT, FEE = 900_000_000, 9_000_000
PAYOUT = AMOUNT - FEE


@pytest.mark.parametrize("balance,expected", [
    (0, None),                 # empty - nothing
    (AMOUNT, "confirm"),       # exactly the required amount without a notification -> ConfirmDeposit
    (AMOUNT - 1, "return"),    # 1 min. unit less -> return everything
    (AMOUNT + 1, "return"),    # more -> return everything
])
def test_awaiting_action(balance, expected):
    assert watcher.awaiting_action(AMOUNT, balance) == expected


def closed(state, flags, balance):
    return watcher.closed_actions(state, flags, AMOUNT, PAYOUT, FEE, balance)


def test_closed_empty_does_nothing():
    for state in (STATE_RELEASED, STATE_REFUNDED, STATE_CANCELLED):
        assert closed(state, 0, 0) == []


def test_released_with_money_and_no_flags_needs_human():
    # Whose money it is cannot be determined (a failed payout or a late customer transfer): only an incident
    assert closed(STATE_RELEASED, 0, AMOUNT) == ["incident"]


def test_released_flags_retry_first():
    assert closed(STATE_RELEASED, FAILED_PAYOUT, PAYOUT) == ["retry_payout"]
    assert closed(STATE_RELEASED, FAILED_FEE, FEE) == ["retry_fee"]
    assert closed(STATE_RELEASED, FAILED_PAYOUT | FAILED_FEE, AMOUNT) == ["retry_payout", "retry_fee"]
    # Retry plus surplus: the surplus is handled after the retry (the next check sees the remainder)
    assert closed(STATE_RELEASED, FAILED_PAYOUT, PAYOUT + 5) == ["retry_payout"]


def test_flag_without_money_is_not_retried():
    # Not enough money for the retry - nothing to retry; the remainder - to a human
    assert closed(STATE_RELEASED, FAILED_PAYOUT, 100) == ["incident"]
    # An emergency refund from an empty cancelled escrow sets a flag, but there is no money - no noise
    assert closed(STATE_REFUNDED, FAILED_REFUND, 0) == []


def test_refunded_and_cancelled_return_to_customer():
    assert closed(STATE_REFUNDED, 0, 5_000_000) == ["return"]
    assert closed(STATE_REFUNDED, FAILED_REFUND, AMOUNT) == ["retry_refund"]
    assert closed(STATE_CANCELLED, 0, AMOUNT) == ["return"]
    assert closed(STATE_CANCELLED, 0, 1) == ["return"]


def test_stable_waits(monkeypatch):
    watcher._seen_since.clear()
    assert watcher.stable("d1", "k", now=1000.0) is False                       # first observation
    assert watcher.stable("d1", "k", now=1000.0 + watcher.STABLE_FOR - 1) is False
    assert watcher.stable("d1", "k", now=1000.0 + watcher.STABLE_FOR) is True
    assert watcher.stable("d1", "k2", now=2000.0) is False                     # another condition - the countdown restarts
    watcher.forget("d1")
    assert watcher.stable("d1", "k", now=5000.0) is False

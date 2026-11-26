"""Deal money: deposit, fee and payout - in integer minimal USDT units (no float).

Two models (MON-01):
  - "fee on top" (new deals, contract v3): the executor receives exactly the agreed amount - a WHOLE number of USDT,
    fee = amount x fee_bps / 10000 (1 % of a whole number is always exact, to cents), the customer deposits amount + fee.
    100 -> fee 1 -> deposit 101; 37 -> 0.37 -> 37.37. The deal stores fee_amount (the exact fee).
  - "fee from the amount" (old deals, fee_amount = NULL): deposit = deal amount, fee = deposit x fee_bps // 10000,
    the executor gets the rest (900 -> 9 -> 891).

deals.amount in both models is the DEPOSIT (what the customer deposits and what is recorded in the escrow); the
watcher and deposit delivery compare the escrow against it.
"""
from decimal import Decimal

from app.terms import USDT_UNITS, to_units


class MoneyError(ValueError):
    pass


def fee_on_top(payout: Decimal, fee_bps: int) -> Decimal:
    """Fee on top for the executor amount. The amount must be a whole number of USDT, otherwise MoneyError('amount_not_integer').
    For a whole amount and integer fee_bps the result is exact (at most 4 decimals; at 1 % - cents)."""
    payout = Decimal(payout)
    if payout != payout.to_integral_value():
        raise MoneyError("amount_not_integer")
    units = to_units(payout) * fee_bps
    if units % 10000:
        raise MoneyError("fee_not_exact")   # impossible with a whole amount and integer fee_bps - protection against a configuration error
    return Decimal(units // 10000) / Decimal(USDT_UNITS)


def deal_money(deal) -> tuple[int, int, int]:
    """(deposit, fee, executor payout) in minimal units - exactly as the escrow computes them."""
    deposit = to_units(deal.amount)
    if deal.fee_amount is not None:
        fee = to_units(deal.fee_amount)
    else:
        fee = deposit * deal.fee_bps // 10000
    return deposit, fee, deposit - fee


def fmt_units(units: int) -> str:
    """Minimal units -> USDT string without trailing zeros: 101000000 -> '101', 37370000 -> '37.37'."""
    return format((Decimal(units) / Decimal(USDT_UNITS)).normalize(), "f")


def split_deal(deal) -> tuple[str, str]:
    """(fee, executor payout) as strings for the API and messages."""
    _, fee, payout = deal_money(deal)
    return fmt_units(fee), fmt_units(payout)

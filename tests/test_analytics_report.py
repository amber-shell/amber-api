"""Business analytics: gas spending from the operator history (app/gas_ledger.py) and report intervals."""
from datetime import date

import pytest

from app.analytics_report import bucket_labels, bucket_of, fmt_nano, parse_period
from app.gas_ledger import classify, summarize

OP_PEER = "0:AAAA"
OWNER_WALLET = "0:BBBB"
T = 1795000000   # 2026-11-17


def tx(before, after, src=None, opcode=None, bounced=False, outs=(), now=T, lt=1, fee=0):
    """A transaction changing the balance before -> after: incoming value or outgoing for the difference (minus fees)."""
    delta = after - (before or 0)
    in_value = delta + fee if delta + fee > 0 else 0
    out_value = in_value - delta - fee
    msgs = [{"destination": o[0], "bounced": o[1], "value": "0", "fwd_fee": "0",
             "opcode": o[2] if len(o) > 2 else "0x45530001"} for o in outs]
    if msgs:
        msgs[0]["value"] = str(out_value)
    return {"lt": str(lt), "now": now, "total_fees": str(fee),
            "in_msg": {"source": src, "opcode": opcode, "bounced": bounced, "value": str(in_value) if src else None},
            "out_msgs": msgs}


def test_owner_topup_is_not_a_cost():
    r = classify(tx(None, 2_000_000_000, src=OWNER_WALLET, opcode="0x00000000"), set())
    assert r["topup"] == 2_000_000_000 and r["cost"] == 0


def test_command_is_a_cost_and_remembers_the_escrow():
    r = classify(tx(2_000_000_000, 1_699_000_000, opcode="0x7369676e", outs=[(OP_PEER, False)]), set())
    assert r["cost"] == 301_000_000 and r["topup"] == 0 and r["new_peers"] == {OP_PEER}


def test_money_back_from_escrow_is_a_return():
    r = classify(tx(1_699_000_000, 1_979_000_000, src=OP_PEER.lower()), {OP_PEER})
    assert r["cost"] == -280_000_000 and r["topup"] == 0


def test_jetton_excess_and_bounce_are_returns():
    excess = classify(tx(1, 30_000_001, src="0:CCCC", opcode="0xd53276db"), set())
    bounce = classify(tx(1, 300_000_001, src="0:DDDD", opcode="0x00000000", bounced=True), set())
    assert excess["cost"] == -30_000_000 and bounce["cost"] == -300_000_000
    assert excess["topup"] == bounce["topup"] == 0


def test_customer_wallet_is_not_an_escrow():
    """The operator delivered a deposit to the customer's wallet (op 0x73696e74) - later a transfer from that wallet is a top-up."""
    relay = classify(tx(2_000_000_000, 1_690_000_000, opcode="0x7369676e", outs=[("0:CUST", False, "0x73696e74")]), set())
    assert relay["new_peers"] == set()
    back = classify(tx(1_690_000_000, 3_690_000_000, src="0:CUST"), set())
    assert back["topup"] == 2_000_000_000 and back["cost"] == 0


def test_bounced_outgoing_does_not_make_a_peer():
    r = classify(tx(10, 9, src="0:EEEE", opcode="0x00000000", outs=[("0:EEEE", True)]), set())
    assert r["new_peers"] == set()


def test_summary_balance_identity():
    """End balance = top-ups - cost (the wallet started from zero)."""
    txs = [tx(None, 2_000_000_000, src=OWNER_WALLET, opcode="0x00000000", lt=1),
           tx(2_000_000_000, 1_699_000_000, opcode="0x7369676e", outs=[(OP_PEER, False)], lt=2),
           tx(1_699_000_000, 1_979_000_000, src=OP_PEER, lt=3),
           tx(1_979_000_000, 2_979_000_000, src=OWNER_WALLET, opcode="0x00000000", now=T + 86400, lt=4)]
    days, added, balance = summarize(txs, set())
    assert added == {OP_PEER} and balance == 2_979_000_000
    cost = sum(d["cost"] for d in days.values())
    topups = sum(d["topups"] for d in days.values())
    assert cost == 21_000_000 and topups == 3_000_000_000 and topups - cost == 2_979_000_000
    assert [d["txs"] for d in days.values()] == [3, 1]
    assert [d["balance_end"] for d in days.values()] == [1_979_000_000, 2_979_000_000]


def test_delta_counts_forward_fees_and_tx_fees():
    """As in the real history: the balance decreases by value + fwd_fee of each outgoing and by total_fees."""
    from app.gas_ledger import tx_delta
    t = {"total_fees": "950000", "in_msg": {"value": None},
         "out_msgs": [{"value": "300000000", "fwd_fee": "666672"}, {"value": "50000000", "fwd_fee": "400000"}]}
    assert tx_delta(t) == -(300_000_000 + 666_672 + 50_000_000 + 400_000 + 950_000)


def test_buckets():
    assert bucket_of(date(2026, 11, 22), "week") == date(2026, 11, 16)   # Sunday -> Monday
    assert bucket_labels(date(2026, 11, 28), date(2026, 12, 3), "day")[-1] == date(2026, 12, 3)
    assert bucket_labels(date(2026, 11, 20), date(2027, 2, 1), "month") == [
        date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)]
    assert len(bucket_labels(date(2026, 11, 2), date(2026, 11, 22), "week")) == 3


def test_parse_period():
    today = date(2026, 11, 23)
    assert parse_period(None, None, "day", today) == (date(2026, 10, 25), today)
    for args, code in [(("2026-11-23", "2026-11-01", "day"), "bad_period"), (("x", None, "day"), "bad_date"),
                       ((None, None, "year"), "bad_bucket"), (("2020-01-01", None, "day"), "range_too_large")]:
        with pytest.raises(ValueError, match=code):
            parse_period(*args, today)
    assert parse_period("2020-01-01", None, "month", today)[0] == date(2020, 1, 1)


def test_fmt_nano():
    assert fmt_nano(150_000_000) == "0.15" and fmt_nano(0) == "0" and fmt_nano(-21_000_000) == "-0.021"

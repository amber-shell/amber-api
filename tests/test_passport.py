"""GROW-05: pure functions of the "Deal passport" (app/passport.py)."""
from app.passport import CODE_RE, lost_side, on_time_pct


def test_on_time_rounds_down():
    assert on_time_pct(0, 0) is None
    assert on_time_pct(3, 3) == 100
    assert on_time_pct(249, 250) == 99   # 99.6 % is not "100 %"
    assert on_time_pct(1, 3) == 33


def test_lost_side():
    assert lost_side("resolve_release") == "customer"   # paid out to the executor - the customer lost
    assert lost_side("resolve_refund") == "executor"
    assert lost_side("approve") is None


def test_code_format():
    assert CODE_RE.match("Ab3-x_9Zq1Lm")
    assert not CODE_RE.match("a b")
    assert not CODE_RE.match("x" * 25)
    assert not CODE_RE.match("")

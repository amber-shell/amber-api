"""SEC-15: rules "where to check and what to do with the result" (app/aml_flow.py)."""
from datetime import datetime, timedelta

from app import aml_flow
from app.aml import GREEN, RED, UNKNOWN, YELLOW, AmlResult, Finding
from app.aml_flow import aml_reason, incident_items, make_item, make_summary, needs_screen, unavailable_sources, worst

A = "0:" + "aa" * 32
NOW = datetime(2026, 11, 20, 12, 0)


def test_worst():
    assert worst([]) == GREEN
    assert worst([GREEN, UNKNOWN]) == UNKNOWN
    assert worst([UNKNOWN, YELLOW, GREEN]) == YELLOW
    assert worst([YELLOW, RED]) == RED


def test_needs_screen():
    assert needs_screen(None, NOW)
    assert not needs_screen({"level": GREEN, "at": NOW.isoformat()}, NOW)
    assert not needs_screen({"level": RED, "at": (NOW - timedelta(days=30)).isoformat()}, NOW)   # final result
    fresh_unknown = {"level": UNKNOWN, "at": (NOW - timedelta(minutes=5)).isoformat()}
    assert not needs_screen(fresh_unknown, NOW)                                                 # wait
    assert needs_screen({"level": UNKNOWN, "at": (NOW - aml_flow.RETRY_AFTER).isoformat()}, NOW)
    assert needs_screen({"level": UNKNOWN}, NOW)


def test_summary_and_incident_items():
    red = AmlResult(A, RED, [Finding("scam_flag", RED, {"name": "Fake"})], check_id=7)
    green = AmlResult("0:" + "bb" * 32, GREEN, [], cached=True, check_id=8)
    items = [make_item("customer", red), make_item("executor", green)]
    s = make_summary(items, NOW)
    assert s["level"] == RED and s["at"] == NOW.isoformat()
    assert items[0]["display"].startswith(("0Q", "kQ")) and items[0]["codes"] == ["scam_flag"]
    brief = incident_items(s)
    assert brief == [{"role": "customer", "display": items[0]["display"], "level": RED,
                      "findings": [{"code": "scam_flag", "level": RED, "details": {"name": "Fake"}}]}]
    empty = make_summary([], NOW, level=UNKNOWN, error="no_senders")
    assert empty["level"] == UNKNOWN and empty["error"] == "no_senders" and empty["items"] == []


def test_unavailable_sources():
    unk = AmlResult(A, UNKNOWN, [Finding("source_unavailable", UNKNOWN, {"sources": ["tonapi_account", "tonapi_events"]})])
    s = make_summary([make_item("executor", unk)], NOW)
    assert s["level"] == UNKNOWN and unavailable_sources(s) == "tonapi_account, tonapi_events"
    assert unavailable_sources(make_summary([make_item("executor", AmlResult(A, GREEN, []))], NOW)) is None


def test_aml_reason():
    ok = {"level": GREEN, "at": NOW.isoformat(), "items": []}
    # monitor - never hold the payout
    assert aml_reason({"accept": {"level": RED}}, enforced=False) is None
    assert aml_reason(None, enforced=False) is None
    # enforce: all green - no reason
    assert aml_reason({"accept": ok, "deposit": ok, "payout": ok}, enforced=True) is None
    # enforce: red on "Accept"
    r = aml_reason({"accept": {"level": RED}, "deposit": ok, "payout": ok}, enforced=True)
    assert r == {"code": "aml", "level": RED, "contexts": "accept"}
    # enforce: yellow deposit sender
    assert aml_reason({"accept": ok, "deposit": {"level": YELLOW}, "payout": ok}, enforced=True)["contexts"] == "deposit"
    # enforce: the executor could not be checked before payout or there is no check
    assert aml_reason({"accept": ok, "deposit": ok, "payout": {"level": UNKNOWN}}, enforced=True)["level"] == UNKNOWN
    assert aml_reason({"accept": ok, "deposit": ok}, enforced=True)["contexts"] == "payout"
    # "not checked" for deposit senders (TonAPI has not indexed yet) - not a reason by itself
    assert aml_reason({"accept": ok, "deposit": {"level": UNKNOWN}, "payout": ok}, enforced=True) is None

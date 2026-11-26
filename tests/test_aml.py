"""SEC-15: traffic light, OFAC parsing, TonAPI client on fake responses."""
import asyncio

import httpx
import pytest
from ton_core import Address

from app import aml
from app.aml import (Finding, GREEN, LIST_ALLOW, LIST_BLOCK, RED, UNKNOWN, YELLOW, decide, external_findings,
                     live_findings, normalize, parse_ofac)

A = "0:" + "aa" * 32
SCAMMER = "0:" + "bb" * 32
SANCTIONED = "0:" + "cc" * 32
EXCHANGE = "0:" + "dd" * 32
FRIENDLY = Address(A).to_str(is_user_friendly=True, is_bounceable=False, is_test_only=True)


def test_normalize_all_forms():
    assert normalize(A.upper().replace("0:", "0:")) == A
    assert normalize(FRIENDLY) == A
    with pytest.raises(aml.AmlError) as e:
        normalize("not-an-address")
    assert e.value.code == "aml_address_invalid"
    broken = FRIENDLY[:-2] + ("AA" if FRIENDLY[-2:] != "AA" else "BB")   # broken CRC
    with pytest.raises(aml.AmlError):
        normalize(broken)


def test_external_findings():
    assert external_findings(A, account={"address": A}, incoming=[], ofac=set()) == []
    f = external_findings(A, account={"is_scam": True, "name": "Fake Tonkeeper"}, incoming=[], ofac=set())
    assert [(x.code, x.level) for x in f] == [("scam_flag", RED)] and f[0].details["name"] == "Fake Tonkeeper"
    assert [x.code for x in external_findings(A, account={}, incoming=[], ofac={A})] == ["sanctions"]
    incoming = [
        {"source": SCAMMER, "is_scam": True, "amount": 5_000_000, "utime": 1},
        {"source": SCAMMER, "is_scam": True, "amount": 2_500_000, "utime": 2},
        {"source": EXCHANGE, "is_scam": False, "amount": 100_000_000, "utime": 3},
        {"source": SANCTIONED, "is_scam": False, "amount": 1_000_000, "utime": 4},
        {"source": A, "is_scam": True, "amount": 1, "utime": 5},          # to itself - does not count
    ]
    f = {x.code: x for x in external_findings(A, account={}, incoming=incoming, ofac={SANCTIONED})}
    assert f["source_scam"].level == YELLOW and f["source_scam"].details == {"count": 2, "usdt": 7.5, "sources": [SCAMMER]}
    assert f["source_sanctions"].level == RED and f["source_sanctions"].details["sources"] == [SANCTIONED]
    assert set(f) == {"source_scam", "source_sanctions"}


def test_live_findings():
    now = 1_800_000_000
    src = {"incoming_sources": [SCAMMER, EXCHANGE], "first_activity": now - 3600}
    f = live_findings(A, sources=src, blocked={EXCHANGE}, amount_units=None, now_ts=now)
    assert [(x.code, x.level) for x in f] == [("source_blocklist", YELLOW)] and f[0].details["sources"] == [EXCHANGE]
    big = aml.NEW_WALLET_USDT * aml.USDT_UNITS
    assert [x.code for x in live_findings(A, sources=src, blocked=set(), amount_units=big, now_ts=now)] == ["new_wallet"]
    assert live_findings(A, sources=src, blocked=set(), amount_units=big - 1, now_ts=now) == []      # smaller amount
    old = {"first_activity": now - (aml.NEW_WALLET_HOURS * 3600 + 1)}
    assert live_findings(A, sources=old, blocked=set(), amount_units=big, now_ts=now) == []          # old wallet
    assert live_findings(A, sources={}, blocked=set(), amount_units=big, now_ts=now) == []           # age unknown


def test_decide():
    red, yellow = Finding("scam_flag", RED), Finding("source_scam", YELLOW)
    assert decide([], failed=[], list_kind=None)[0] == GREEN
    assert decide([yellow], failed=[], list_kind=None)[0] == YELLOW
    assert decide([yellow, red], failed=[], list_kind=None)[0] == RED
    level, f = decide([], failed=["tonapi_account"], list_kind=None)
    assert level == UNKNOWN and f[-1].code == "source_unavailable"
    assert decide([yellow], failed=["tonapi_account"], list_kind=None)[0] == YELLOW   # bad beats "did not respond"
    level, f = decide([red], failed=[], list_kind=LIST_ALLOW)
    assert level == GREEN and f[0].code == "allowlist" and f[1].code == "scam_flag"   # a human decision, findings visible
    level, f = decide([], failed=[], list_kind=LIST_BLOCK)
    assert level == RED and f[0].code == "blocklist"


def test_parse_ofac():
    sample = (
        '36,"SOME PERSON","individual","SDGT",-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,'
        '"Digital Currency Address - XBT 1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa; '
        'Digital Currency Address - TRX TXYZabcdefghijklmnopqrstuvwxyz1234; '
        f'Digital Currency Address - TON {FRIENDLY}; '
        f'Digital Currency Address - USDT {SANCTIONED.upper()}; '
        'alt. Digital Currency Address - ETH 0x8576acc5c05d6ce88f4e49bf65bdf0c62f91353c."\n'
        f'37,"OTHER","individual","SDGT","Digital Currency Address - TON {EXCHANGE}."\n'   # the entry ends with a period
    )
    total, ton = parse_ofac(sample)
    assert total == 6
    assert ton == {A, SANCTIONED, EXCHANGE}
    assert parse_ofac("no crypto here") == (0, set())


_REAL_CLIENT = httpx.AsyncClient


def _api_with(handler):
    api = aml.TonApi(network="testnet", api_key="KEY", rps=1000)

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_CLIENT(*args, **kwargs)
    return api, patched


def test_tonapi_client(monkeypatch):
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path, dict(request.url.params), request.headers.get("authorization")))
        if request.url.path.endswith("/history"):
            return httpx.Response(200, json={"operations": [
                {"operation": "transfer", "utime": 10, "amount": "909000000",
                 "source": {"address": SCAMMER.upper(), "is_scam": True, "is_wallet": True},
                 "destination": {"address": A, "is_scam": False, "is_wallet": True}},
                {"operation": "transfer", "utime": 11, "amount": "5",                      # outgoing - does not count
                 "source": {"address": A, "is_scam": False, "is_wallet": True},
                 "destination": {"address": EXCHANGE, "is_scam": False, "is_wallet": True}},
                {"operation": "mint", "utime": 12, "amount": "7", "destination": {"address": A, "is_scam": False, "is_wallet": True}},
            ]})
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json={"events": [{"timestamp": 1700000000}]})
        if request.url.path.endswith(SCAMMER):
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json={"address": A, "is_wallet": True})

    api, patched = _api_with(handler)
    monkeypatch.setattr(aml.httpx, "AsyncClient", patched)

    async def run():
        acc = await api.account(A)
        missing = await api.account(SCAMMER)
        inc = await api.incoming_jetton(A, "0:" + "ee" * 32)
        first = await api.first_activity(A)
        return acc, missing, inc, first
    acc, missing, inc, first = asyncio.run(run())
    assert acc == {"address": A, "is_wallet": True} and "is_scam" not in acc
    assert missing == {}
    assert inc == [{"source": SCAMMER, "is_scam": True, "amount": 909000000, "utime": 10}]
    assert first == 1700000000
    assert calls[0][1] == f"/v2/accounts/{A}" and calls[0][3] == "Bearer KEY"
    assert calls[2][1] == f"/v2/jettons/{'0:' + 'ee' * 32}/accounts/{A}/history" and calls[2][2] == {"limit": str(aml.HISTORY_LIMIT)}
    assert calls[3][2] == {"limit": "1", "sort_order": "asc"}


def test_tonapi_retry_and_fail(monkeypatch):
    seq = iter([429, 200])
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
    monkeypatch.setattr(aml.asyncio, "sleep", fake_sleep)

    def handler(request):
        code = next(seq, 503)
        return httpx.Response(code, json={"address": A} if code == 200 else {})
    api, patched = _api_with(handler)
    monkeypatch.setattr(aml.httpx, "AsyncClient", patched)
    assert asyncio.run(api.account(A)) == {"address": A}          # 429 -> retry -> success

    api2, patched2 = _api_with(lambda r: httpx.Response(503, json={}))
    monkeypatch.setattr(aml.httpx, "AsyncClient", patched2)
    with pytest.raises(aml.SourceUnavailable):
        asyncio.run(api2.account(A))                                 # 3 attempts - source unavailable

    api3, patched3 = _api_with(lambda r: httpx.Response(401, json={}))
    monkeypatch.setattr(aml.httpx, "AsyncClient", patched3)
    with pytest.raises(aml.SourceUnavailable) as e:
        asyncio.run(api3.account(A))                                 # invalid key - no retries
    assert "401" in str(e.value)


def test_mode_problems(monkeypatch):
    monkeypatch.setattr(aml, "AML_MODE", "monitor")
    assert aml.mode_problems() == [] and aml.enabled() and not aml.enforced()
    monkeypatch.setattr(aml, "AML_MODE", "enforce")
    assert aml.enforced()
    monkeypatch.setattr(aml, "AML_MODE", "off")
    assert not aml.enabled()
    monkeypatch.setattr(aml, "AML_MODE", "monitr")
    assert aml.mode_problems()

"""AML checks of wallet addresses (SEC-15).

Catches the obvious: addresses flagged as scam, our blocklist, OFAC sanctions, money coming from such addresses.
Does not catch professional laundering (fresh addresses, bridges) - that needs the label database of a paid AML service.

Traffic light:
  red     - address flagged as scam (TonAPI is_scam), in our blocklist or in the OFAC sanctions list;
            money came directly from a sanctioned address
  yellow  - recent USDT inflows include money from a scam address or from our blocklist;
            wallet younger than AML_NEW_WALLET_HOURS and amount >= AML_NEW_WALLET_USDT
  unknown - an external source did not respond (the caller decides: on binding - let through, before payout - wait)
  green   - nothing found
Allowlist (allow) - a human reviewed a false alarm: the address is green whatever external sources say.

AML_MODE: off - do not check; monitor (default) - check, record and create incidents, but block nothing
(we watch the false-alarm rate); enforce - block. The module itself blocks nothing - the call sites
(app/aml_flow.py) decide via enforced().

Sources:
  - TonAPI (tonapi.io / testnet.tonapi.io), opentonapi schema: Account and AccountAddress have is_scam ("address
    seen in fraud", Tonkeeper moderation flags) and name; if the address is not flagged, getAccount simply has NO
    is_scam field (verified live on testnet). USDT history: GET /v2/jettons/{minter}/accounts/{addr}/history
    (source/destination - owner wallets with is_scam). Free ~1 request/sec (doc pages disagree:
    1 RPS and 1 request per 4 sec) -> own rate limiter and retry on 429. Key - TONAPI_API_KEY (tonconsole.com,
    header Authorization: Bearer).
  - OFAC SDN.CSV (free, updated by the US Treasury): addresses are written as "Digital Currency Address - XBT ...".
    No TON addresses in the list yet (at the time of writing) - loading is kept for the future.
  - OpenSanctions - commercial license only for businesses; Re:Doubt - the site did not open. Not used.
"""
import asyncio
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ton_core import Address

from app.models import AmlCheck, AmlListEntry, SystemState

GREEN, YELLOW, RED, UNKNOWN, INFO = "green", "yellow", "red", "unknown", "info"
LEVEL_ORDER = {GREEN: 0, UNKNOWN: 1, YELLOW: 2, RED: 3}

MODES = ("off", "monitor", "enforce")
AML_MODE = os.getenv("AML_MODE", "monitor").strip().lower()

TONAPI_API_KEY = os.getenv("TONAPI_API_KEY", "").strip()
TONAPI_RPS = float(os.getenv("AML_TONAPI_RPS", "1"))
HISTORY_LIMIT = int(os.getenv("AML_HISTORY_LIMIT", "50"))      # how many recent USDT operations to inspect
NEW_WALLET_HOURS = int(os.getenv("AML_NEW_WALLET_HOURS", "24"))
NEW_WALLET_USDT = int(os.getenv("AML_NEW_WALLET_USDT", "1000"))
OFAC_URL = os.getenv("AML_OFAC_URL", "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/SDN.CSV")
OFAC_STATE_KEY = "aml_ofac"

# How long an external check result lives (cache). unknown is not cached - we ask again next time.
TTL = {GREEN: timedelta(days=7), YELLOW: timedelta(days=1), RED: timedelta(days=1), UNKNOWN: timedelta(0)}

USDT_UNITS = 1_000_000
LIST_BLOCK, LIST_ALLOW = "block", "allow"
TIMEOUT = httpx.Timeout(15.0, connect=10.0)


class AmlError(Exception):
    """Input error (malformed address, unknown list kind). The code is for the API response."""
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SourceUnavailable(Exception):
    """An external source did not respond (network, 5xx, 429 after retries)."""


def mode_problems() -> list[str]:
    return [] if AML_MODE in MODES else [f"AML_MODE={AML_MODE!r}: allowed values are off, monitor or enforce"]


def enabled() -> bool:
    return AML_MODE != "off"


def enforced() -> bool:
    return AML_MODE == "enforce"


def normalize(address: str) -> str:
    """Any TON address form -> lowercase raw "0:<64 hex>". Malformed address - AmlError('aml_address_invalid')."""
    try:
        return Address(str(address).strip()).to_str(is_user_friendly=False).lower()
    except Exception:
        raise AmlError("aml_address_invalid") from None


def _try_normalize(address: str | None) -> str | None:
    if not address:
        return None
    try:
        return normalize(address)
    except AmlError:
        return None


# ------------------------- Findings and verdict (pure functions, covered by tests) -------------------------

@dataclass
class Finding:
    code: str
    level: str
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"code": self.code, "level": self.level, **({"details": self.details} if self.details else {})}

    @staticmethod
    def from_dict(d: dict) -> "Finding":
        return Finding(d["code"], d["level"], d.get("details") or {})


@dataclass
class AmlResult:
    address: str
    level: str
    findings: list[Finding]
    cached: bool = False
    check_id: int | None = None

    @property
    def codes(self) -> list[str]:
        return [f.code for f in self.findings]

    def to_dict(self) -> dict:
        return {"address": self.address, "level": self.level, "findings": [f.to_dict() for f in self.findings],
                "cached": self.cached, "check_id": self.check_id}


def _sample(addresses: list[str], n: int = 3) -> list[str]:
    return sorted(set(addresses))[:n]


def external_findings(address: str, *, account: dict | None, incoming: list[dict], ofac: set[str]) -> list[Finding]:
    """Findings from external data (the part that is cached).

    account - TonAPI getAccount response (or None if not requested); incoming - USDT inflows to the address:
    [{"source": raw, "is_scam": bool, "amount": int (min. units), "utime": int}]; ofac - raw sanctioned addresses.
    """
    found: list[Finding] = []
    if account and account.get("is_scam"):
        found.append(Finding("scam_flag", RED, {"name": account["name"]} if account.get("name") else {}))
    if address in ofac:
        found.append(Finding("sanctions", RED))

    by_code: dict[str, list[dict]] = {}
    for op in incoming:
        src = op.get("source")
        if not src or src == address:
            continue
        if src in ofac:
            by_code.setdefault("source_sanctions", []).append(op)
        elif op.get("is_scam"):
            by_code.setdefault("source_scam", []).append(op)
    for code, level in (("source_sanctions", RED), ("source_scam", YELLOW)):
        ops = by_code.get(code)
        if ops:
            found.append(Finding(code, level, {"count": len(ops), "usdt": sum(int(o.get("amount") or 0) for o in ops)
                                               / USDT_UNITS, "sources": _sample([o["source"] for o in ops])}))
    return found


def live_findings(address: str, *, sources: dict, blocked: set[str], amount_units: int | None,
                  now_ts: float) -> list[Finding]:
    """Findings recomputed on every check, even from cache: money sources from our blocklist
    (a human may have added an address a minute ago) and "new wallet + large amount" (each deal has its own amount)."""
    found: list[Finding] = []
    srcs = [s for s in (sources.get("incoming_sources") or []) if s in blocked and s != address]
    if srcs:
        found.append(Finding("source_blocklist", YELLOW, {"sources": _sample(srcs)}))
    first = sources.get("first_activity")
    if (first and amount_units is not None and amount_units >= NEW_WALLET_USDT * USDT_UNITS
            and now_ts - first < NEW_WALLET_HOURS * 3600):
        found.append(Finding("new_wallet", YELLOW, {"hours": NEW_WALLET_HOURS, "age_hours": round((now_ts - first) / 3600, 1)}))
    return found


def decide(findings: list[Finding], *, failed: list[str], list_kind: str | None) -> tuple[str, list[Finding]]:
    """Final level. Allowlist - green (a human decision); blocklist - red. Then: red > yellow >
    unknown (a source did not respond and nothing bad was found) > green."""
    if list_kind == LIST_ALLOW:
        return GREEN, [Finding("allowlist", INFO)] + findings
    if list_kind == LIST_BLOCK:
        return RED, [Finding("blocklist", RED)] + findings
    levels = {f.level for f in findings}
    if RED in levels:
        return RED, findings
    if YELLOW in levels:
        return YELLOW, findings
    if failed:
        return UNKNOWN, findings + [Finding("source_unavailable", UNKNOWN, {"sources": failed})]
    return GREEN, findings


# ------------------------- OFAC -------------------------

_DCA = re.compile(r"Digital Currency Address - ([A-Za-z0-9]+)\s+([^;\s\"]+)")
_TON_RAW = re.compile(r"-?\d+:[0-9a-fA-F]{64}")
_TON_FRIENDLY = re.compile(r"[A-Za-z0-9_\-+/]{48}")


def parse_ofac(text: str) -> tuple[int, set[str]]:
    """From SDN.CSV: (total crypto addresses, TON addresses in raw form). A TON address is recognised by its form, not by
    the currency code (OFAC has never published a TON code); the user-friendly form is CRC-checked when parsed."""
    found = _DCA.findall(text)
    ton: set[str] = set()
    for _code, value in found:
        value = value.rstrip(".,")   # the last address of an entry ends with a period: "... 0x8576...353c."
        if _TON_RAW.fullmatch(value) or _TON_FRIENDLY.fullmatch(value):
            raw = _try_normalize(value)
            if raw:
                ton.add(raw)
    return len(found), ton


async def refresh_ofac(db: AsyncSession) -> dict:
    """Download the OFAC list and store TON addresses in system_state (once a day, from the watcher).
    The caller commits. Network error - SourceUnavailable (the old list stays)."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0), follow_redirects=True) as client:
            r = await client.get(OFAC_URL)
            r.raise_for_status()
            text = r.content.decode("latin-1")
    except httpx.HTTPError as e:
        raise SourceUnavailable(f"ofac: {type(e).__name__}") from None
    total, ton = parse_ofac(text)
    if total == 0:   # the file format changed - do not overwrite the old list with an empty one
        raise SourceUnavailable("ofac: no addresses found in the file - did the format change?")
    value = {"fetched_at": datetime.utcnow().isoformat(), "total": total, "ton": sorted(ton)}
    row = await db.get(SystemState, OFAC_STATE_KEY)
    if row is None:
        db.add(SystemState(key=OFAC_STATE_KEY, value=value))
    else:
        row.value = value
    return value


async def ofac_addresses(db: AsyncSession) -> set[str]:
    row = await db.get(SystemState, OFAC_STATE_KEY)
    return set((row.value or {}).get("ton") or []) if row else set()


# ------------------------- TonAPI -------------------------

class TonApi:
    """Small TonAPI client: read-only, own rate limiter (per process) and retry on 429."""

    def __init__(self, network: str | None = None, api_key: str | None = None, rps: float | None = None):
        if network is None:
            from app.chain.client import get_network
            network = get_network()
        self.base = "https://testnet.tonapi.io" if network == "testnet" else "https://tonapi.io"
        key = TONAPI_API_KEY if api_key is None else api_key
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.interval = 1.0 / (rps or TONAPI_RPS) + 0.1
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def _request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None):
        for attempt in range(3):
            async with self._lock:
                wait = self._last + self.interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last = time.monotonic()
                try:
                    async with httpx.AsyncClient(timeout=TIMEOUT, headers=self.headers) as client:
                        r = await client.request(method, self.base + path, params=params, json=json)
                except httpx.HTTPError as e:
                    err = f"tonapi: {type(e).__name__}"
                    r = None
            if r is not None:
                if r.status_code == 404:
                    return None
                if r.status_code == 429 or r.status_code >= 500:
                    err = f"tonapi: HTTP {r.status_code}"
                elif r.status_code >= 400:
                    raise SourceUnavailable(f"tonapi: HTTP {r.status_code}")
                else:
                    return r.json()
            await asyncio.sleep(2 * (attempt + 1))
        raise SourceUnavailable(err)

    async def account(self, address: str) -> dict:
        return await self._request("GET", f"/v2/accounts/{address}") or {}

    async def incoming_jetton(self, address: str, minter: str, limit: int = HISTORY_LIMIT) -> list[dict]:
        """Jetton (USDT) inflows to an address: [{"source", "is_scam", "amount", "utime"}], source - raw."""
        data = await self._request("GET", f"/v2/jettons/{minter}/accounts/{address}/history", params={"limit": limit})
        result = []
        for op in (data or {}).get("operations") or []:
            if op.get("operation") != "transfer":
                continue
            dst = _try_normalize((op.get("destination") or {}).get("address"))
            src_obj = op.get("source") or {}
            src = _try_normalize(src_obj.get("address"))
            if dst != address or not src:
                continue
            try:
                amount = int(op.get("amount") or 0)
            except (TypeError, ValueError):
                amount = 0
            result.append({"source": src, "is_scam": bool(src_obj.get("is_scam")), "amount": amount,
                           "utime": op.get("utime")})
        return result

    async def first_activity(self, address: str) -> int | None:
        """Time of the wallet's first operation (unix) - for the "new wallet" signal."""
        data = await self._request("GET", f"/v2/accounts/{address}/events",
                                   params={"limit": 1, "sort_order": "asc"})
        events = (data or {}).get("events") or []
        return int(events[0]["timestamp"]) if events and events[0].get("timestamp") else None


_default_api: TonApi | None = None


def default_api() -> TonApi:
    global _default_api
    if _default_api is None:
        _default_api = TonApi()
    return _default_api


def _usdt_minter() -> str:
    from app.chain.config import platform_addresses
    return platform_addresses()["jetton_minter"].to_str(is_user_friendly=False).lower()


# ------------------------- Lists -------------------------

async def list_entry(db: AsyncSession, address: str) -> AmlListEntry | None:
    return (await db.execute(select(AmlListEntry).where(
        AmlListEntry.address == normalize(address), AmlListEntry.removed_at.is_(None)))).scalars().first()


async def blocked_among(db: AsyncSession, addresses: list[str]) -> set[str]:
    if not addresses:
        return set()
    rows = (await db.execute(select(AmlListEntry.address).where(
        AmlListEntry.address.in_(addresses), AmlListEntry.kind == LIST_BLOCK,
        AmlListEntry.removed_at.is_(None)))).scalars().all()
    return set(rows)


async def list_add(db: AsyncSession, address: str, kind: str, note: str, by: str | None) -> AmlListEntry:
    """Add an address to the blocklist or allowlist. A note is required. If the address is already in the other list,
    the old entry is closed (the log is kept). Same list - AmlError('aml_list_exists'). The caller commits."""
    if kind not in (LIST_BLOCK, LIST_ALLOW):
        raise AmlError("aml_list_kind_invalid")
    note = (note or "").strip()
    if not note:
        raise AmlError("aml_note_required")
    raw = normalize(address)
    current = await list_entry(db, raw)
    now = datetime.utcnow()
    if current is not None:
        if current.kind == kind:
            raise AmlError("aml_list_exists")
        current.removed_at, current.removed_by, current.removed_note = now, by, f"-> {kind}: {note}"
        await db.flush()
    entry = AmlListEntry(address=raw, kind=kind, note=note[:2000], added_by=by, added_at=now)
    db.add(entry)
    await db.flush()
    return entry


async def list_remove(db: AsyncSession, address: str, note: str, by: str | None) -> AmlListEntry:
    note = (note or "").strip()
    if not note:
        raise AmlError("aml_note_required")
    current = await list_entry(db, address)
    if current is None:
        raise AmlError("aml_list_missing")
    current.removed_at, current.removed_by, current.removed_note = datetime.utcnow(), by, note[:2000]
    await db.flush()
    return current


# ------------------------- Check -------------------------

async def _external_check(address: str, *, api: TonApi, ofac: set[str]) -> tuple[list[Finding], dict, list[str]]:
    """Query external sources. Returns (findings, sources for the cache, who did not respond)."""
    sources: dict = {"ofac": True}
    failed: list[str] = []
    account, incoming = None, []
    try:
        account = await api.account(address)
        sources["account"] = True
    except SourceUnavailable as e:
        failed.append("tonapi_account")
        sources["account_error"] = str(e)
    try:
        incoming = await api.incoming_jetton(address, _usdt_minter())
        sources["incoming_sources"] = sorted({op["source"] for op in incoming})
    except SourceUnavailable as e:
        failed.append("tonapi_history")
        sources["history_error"] = str(e)
    try:
        sources["first_activity"] = await api.first_activity(address)
    except SourceUnavailable as e:
        failed.append("tonapi_events")
        sources["events_error"] = str(e)
    sources["failed"] = failed
    return external_findings(address, account=account, incoming=incoming, ofac=ofac), sources, failed


async def check_address(db: AsyncSession, address: str, *, context: str, deal_id: str | None = None,
                        telegram_id: str | None = None, amount_units: int | None = None, fresh: bool = False,
                        api: TonApi | None = None, now: datetime | None = None) -> AmlResult:
    """Check an address. fresh=False - a fresh cached result may be used (no TonAPI requests); fresh=True -
    ask the sources again (before payout). A real check is written as a row in aml_checks.
    Lists (block/allow) and "new wallet" are always recomputed. The caller commits."""
    raw = normalize(address)
    now = now or datetime.utcnow()
    cached_row = None
    if not fresh:
        cached_row = (await db.execute(select(AmlCheck).where(AmlCheck.address == raw, AmlCheck.expires_at > now)
                                       .order_by(AmlCheck.checked_at.desc()).limit(1))).scalars().first()
    if cached_row is not None:
        ext = [Finding.from_dict(f) for f in (cached_row.findings or []) if f.get("code") in _EXTERNAL_CODES]
        sources, failed = cached_row.sources or {}, (cached_row.sources or {}).get("failed") or []
    else:
        ext, sources, failed = await _external_check(raw, api=api or default_api(), ofac=await ofac_addresses(db))

    entry = await list_entry(db, raw)
    blocked = await blocked_among(db, list(sources.get("incoming_sources") or []))
    live = live_findings(raw, sources=sources, blocked=blocked, amount_units=amount_units, now_ts=now.timestamp())
    level, findings = decide(ext + live, failed=failed, list_kind=entry.kind if entry else None)

    if cached_row is not None:
        return AmlResult(raw, level, findings, cached=True, check_id=cached_row.id)
    ext_level, _ = decide(ext, failed=failed, list_kind=None)
    row = AmlCheck(address=raw, level=level, findings=[f.to_dict() for f in findings], sources=sources,
                   context=context, deal_id=deal_id, telegram_id=telegram_id, checked_at=now,
                   expires_at=now + TTL[ext_level])
    db.add(row)
    await db.flush()
    return AmlResult(raw, level, findings, cached=False, check_id=row.id)


# Findings taken from the cache (the rest are recomputed every time)
_EXTERNAL_CODES = {"scam_flag", "sanctions", "source_sanctions", "source_scam"}

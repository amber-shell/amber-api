"""AML checks within a deal (SEC-15): where to check and what to do with the result. The address check itself - app/aml.py.

Check points:
  binding  wallet binding (ton_proof) - log only; in enforce a red wallet is not bound
  accept   wallets of both parties on "Accept". monitor - the watcher checks after "Accept" (no delay for people);
           enforce - the web API BEFORE creating the escrow: red -> "Accept" rejected (no gas spent on the escrow, no money)
  deposit  actual USDT senders into the escrow (escrow USDT history in TonAPI) - the customer may pay from another wallet
  payout   the executor's wallet, again (fresh), before the first payout send - the worker

What happens with the result: the verdict goes to deals.aml[context]; red -> incident aml_red (critical, urgent message
to dispatchers), yellow -> aml_yellow; a source did not respond -> incident aml_unavailable (no deal) and retry later.
In monitor nothing else happens (we watch the false-alarm rate). In enforce: red on binding and "Accept" - refusal;
red/yellow anywhere in the deal or "not checked" before payout - the payout waits for a human (reason aml in trust.py).
Refunds to the customer are not delayed (whether refunding to a "dirty" address is allowed is a legal question, LEG-01).
"""
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from ton_core import Address

from app import aml
from app.aml import GREEN, LEVEL_ORDER, RED, UNKNOWN, YELLOW
from app.incidents import is_urgent, raise_incident, resolve_open
from app.models import Deal

CONTEXT_BINDING, CONTEXT_ACCEPT, CONTEXT_DEPOSIT, CONTEXT_PAYOUT = "binding", "accept", "deposit", "payout"
DEAL_CONTEXTS = (CONTEXT_ACCEPT, CONTEXT_DEPOSIT, CONTEXT_PAYOUT)
RETRY_AFTER = timedelta(minutes=15)    # "not checked" (a source did not respond) - retry no earlier than 15 min later.
MAX_SENDERS = 5                        # how many distinct deposit senders to check (usually one)
INCIDENT_KIND = {RED: "aml_red", YELLOW: "aml_yellow"}

# Statuses in which the watcher checks the parties (after "Accept", while the deal is open) and the deposit (after deposit)
ACCEPT_STATUSES = ("accepted", "funded", "in_progress", "submitted", "refund_requested", "disputed", "releasing")
DEPOSIT_STATUSES = ("funded", "in_progress", "submitted", "refund_requested", "disputed", "releasing")


def log(msg: str) -> None:
    print(f"[AML] {datetime.utcnow():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


# ------------------------- Pure functions (covered by tests) -------------------------

def worst(levels) -> str:
    """Worst level: red > yellow > unknown > green. Empty - green."""
    return max(levels, key=lambda lv: LEVEL_ORDER.get(lv, 0), default=GREEN)


def display(raw: str, network: str = "testnet") -> str:
    """Address for people: user-friendly, non-bounceable (as in Profile)."""
    try:
        return Address(raw).to_str(is_user_friendly=True, is_url_safe=True, is_bounceable=False,
                                   is_test_only=network == "testnet")
    except Exception:
        return raw


def make_item(role: str, result: "aml.AmlResult", network: str = "testnet") -> dict:
    return {"role": role, "address": result.address, "display": display(result.address, network),
            "level": result.level, "codes": result.codes, "findings": [f.to_dict() for f in result.findings],
            "check_id": result.check_id, "cached": result.cached}


def make_summary(items: list[dict], now: datetime, **extra) -> dict:
    return {"at": now.isoformat(), "level": worst(i["level"] for i in items) if items else extra.pop("level", GREEN),
            "items": items, **extra}


def needs_screen(entry: dict | None, now: datetime) -> bool:
    """Whether to check the context again: not checked yet, or last time it was "not checked" and RETRY_AFTER has passed."""
    if not entry:
        return True
    if entry.get("level") != UNKNOWN:
        return False
    try:
        return datetime.fromisoformat(entry["at"]) <= now - RETRY_AFTER
    except (KeyError, ValueError):
        return True


def incident_items(summary: dict) -> list[dict]:
    """Short summary for the Control card: what was found and for whom. "Green" entries without findings are not shown."""
    out = []
    for it in summary.get("items") or []:
        if it["level"] == GREEN:
            continue
        out.append({"role": it["role"], "display": it["display"], "level": it["level"],
                    "findings": [f for f in it.get("findings") or [] if f.get("code") != "source_unavailable"]
                    or [{"code": c, "level": it["level"]} for c in it.get("codes") or []]})
    return out


def unavailable_sources(summary: dict) -> str | None:
    """Which sources did not respond (from source_unavailable findings), as a string; None - all responded."""
    names = []
    for it in summary.get("items") or []:
        for f in it.get("findings") or []:
            if f.get("code") == "source_unavailable":
                names += (f.get("details") or {}).get("sources") or ["tonapi"]
    return ", ".join(dict.fromkeys(names)) or None


def aml_reason(deal_aml: dict | None, *, enforced: bool) -> dict | None:
    """Reason to hold the payout (trust.payout_review_reasons). Only in enforce: red/yellow anywhere in the deal,
    or the executor could not be checked before payout (unknown / no check). In monitor - never."""
    if not enforced:
        return None
    deal_aml = deal_aml or {}
    bad = [c for c in DEAL_CONTEXTS if (deal_aml.get(c) or {}).get("level") in (RED, YELLOW)]
    payout = deal_aml.get(CONTEXT_PAYOUT)
    if (not payout or payout.get("level") == UNKNOWN) and CONTEXT_PAYOUT not in bad:
        bad.append(CONTEXT_PAYOUT)
    if not bad:
        return None
    level = worst((deal_aml.get(c) or {}).get("level") or UNKNOWN for c in bad)
    return {"code": "aml", "level": level, "contexts": ", ".join(bad)}


# ------------------------- Checks by context -------------------------

def _units(deal: Deal) -> int:
    from app.terms import to_units
    return to_units(deal.amount)


async def screen_parties(db: AsyncSession, deal: Deal, *, api=None, deal_id: str | None = "deal",
                         now: datetime | None = None) -> dict:
    """"Accept": the customer's and executor's wallets stored in the deal (they go into the escrow).
    deal_id=None - do not link the deal in the check log (web API in enforce: the deal row is locked by
    its own transaction, and a foreign key to it from another session would wait for that lock)."""
    from app.chain.client import get_network
    now, network = now or datetime.utcnow(), get_network()
    ref = deal.id if deal_id == "deal" else deal_id
    items = []
    for role, wallet, uid in (("customer", deal.customer_wallet, deal.customer_id),
                              ("executor", deal.executor_wallet, deal.executor_id)):
        if wallet:
            r = await aml.check_address(db, wallet, context=CONTEXT_ACCEPT, deal_id=ref, telegram_id=uid,
                                        amount_units=_units(deal), api=api, now=now)
            items.append(make_item(role, r, network))
    return make_summary(items, now)


async def screen_deposit(db: AsyncSession, deal: Deal, *, api=None, now: datetime | None = None) -> dict:
    """Deposit: who actually sent the USDT to the escrow (escrow USDT history in TonAPI: sender - the owner wallet).
    Empty history (TonAPI has not indexed the transfer yet) - "not checked", retry later."""
    from app.chain.client import get_network
    now, network = now or datetime.utcnow(), get_network()
    api = api or aml.default_api()
    try:
        incoming = await api.incoming_jetton(aml.normalize(deal.escrow_address), aml._usdt_minter())
    except aml.SourceUnavailable as e:
        return make_summary([], now, level=UNKNOWN, error=str(e))
    senders = list(dict.fromkeys(op["source"] for op in incoming))[:MAX_SENDERS]
    if not senders:
        return make_summary([], now, level=UNKNOWN, error="no_senders")
    items = []
    for sender in senders:
        r = await aml.check_address(db, sender, context=CONTEXT_DEPOSIT, deal_id=deal.id, amount_units=_units(deal),
                                    api=api, now=now)
        items.append(make_item("sender", r, network))
    return make_summary(items, now)


async def screen_payout(db: AsyncSession, deal: Deal, *, api=None, now: datetime | None = None) -> dict:
    """Before payout: the executor's wallet again (fresh - not from cache)."""
    from app.chain.client import get_network
    now, network = now or datetime.utcnow(), get_network()
    items = []
    if deal.executor_wallet:
        r = await aml.check_address(db, deal.executor_wallet, context=CONTEXT_PAYOUT, deal_id=deal.id,
                                    telegram_id=deal.executor_id, amount_units=_units(deal), fresh=True, api=api,
                                    now=now)
        items.append(make_item("executor", r, network))
    return make_summary(items, now)


SCREENS = {CONTEXT_ACCEPT: screen_parties, CONTEXT_DEPOSIT: screen_deposit, CONTEXT_PAYOUT: screen_payout}


# ------------------------- Recording the result -------------------------

async def apply(db: AsyncSession, deal: Deal, context: str, summary: dict) -> list[str]:
    """Write the verdict to deals.aml and open incidents. The deal must be locked by this same transaction.
    Returns the kinds of NEW urgent incidents (the message to dispatchers goes after commit). The caller commits."""
    deal.aml = {**(deal.aml or {}), context: summary}     # new dict: SQLAlchemy detects the JSON change
    urgent: list[str] = []
    level = summary.get("level")
    kind = INCIDENT_KIND.get(level)
    if kind:
        _, created = await raise_incident(db, kind, deal.id, {f"aml_{context}": incident_items(summary)})
        if created and is_urgent(kind):
            urgent.append(kind)
        log(f"deal {deal.id} ({context}): {level.upper()} - {[(i['role'], i['codes']) for i in summary['items']]}")
    error = summary.get("error") or unavailable_sources(summary)
    if error and error != "no_senders":
        await raise_incident(db, "aml_unavailable", None, {"context": context, "error": error})
    elif any(not i.get("cached") and i["level"] != UNKNOWN for i in summary.get("items") or []):
        await resolve_open(db, "aml_unavailable", None, "TonAPI responds again - checks are running.")
    return urgent


async def run_screen(session_factory, deal_id: str, context: str, *, api=None, extra: dict | None = None) -> dict | None:
    """Check a deal in the given context and record the verdict (watcher: accept, deposit; worker: payout).
    External requests run without locking the deal; the lock is only for recording. Errors do not crash the caller."""
    from app.deal_state import load_deal_locked
    from app.incidents import notify_urgent
    try:
        async with session_factory() as db:
            deal = await db.get(Deal, deal_id)
            if deal is None:
                return None
            summary = await SCREENS[context](db, deal, api=api)
            summary.update(extra or {})
            deal = await load_deal_locked(db, deal_id)
            urgent = await apply(db, deal, context, summary)
            await db.commit()
    except Exception as e:  # noqa: BLE001 - the check must not crash the watcher/worker
        log(f"deal {deal_id} ({context}): check failed - {type(e).__name__}: {e}")
        return None
    for kind in urgent:
        try:
            await notify_urgent(session_factory, kind)
        except Exception as e:  # noqa: BLE001
            log(f"urgent message {kind} was not sent: {type(e).__name__}")
    return summary


async def binding_check(session_factory, address: str, telegram_id: str) -> "aml.AmlResult | None":
    """Wallet binding: check and write to the log (own transaction). Error - None (does not block the binding)."""
    try:
        async with session_factory() as db:
            r = await aml.check_address(db, address, context=CONTEXT_BINDING, telegram_id=telegram_id)
            await db.commit()
    except Exception as e:  # noqa: BLE001
        log(f"binding {telegram_id}: check failed - {type(e).__name__}: {e}")
        return None
    if r.level != GREEN:
        log(f"binding {telegram_id}: wallet {r.address} - {r.level.upper()} {r.codes}")
    return r

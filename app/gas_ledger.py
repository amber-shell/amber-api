"""Business analytics: TON spent on gas, from the operator wallet history on the blockchain.

Source - the operator wallet transactions (toncenter API v3).
Balance change in a transaction = incoming - sum(outgoing + forwarding fee of each outgoing, fwd_fee) - transaction
fees (total_fees: storage, compute, action). Verified on the testnet operator history: the formula matched the
before/after balance difference in all 74 transactions where toncenter returned balances (97 of 250 have none -
so we do not rely on balances). End-of-day balance - a running sum from the very first transaction.

What counts as a top-up (not a cost): a simple transfer (no body or a text comment, opcode 0) that did NOT come
from an escrow and is not a bounce. That is how the owner tops up the wallet. Everything else is a cost or a return:
escrow deploy and commands (TON goes out), remaining GRAM from a closed escrow (WithdrawTon) and command change
(come from the escrow address), change from USDT transfers (opcode excesses), bounces. Escrow = an address the
operator sent an escrow command to (opcode 0x4553xxxx: InitEscrow at deploy, Release, Cancel...); such addresses
accumulate in operator_peers while scanning the history (from the very beginning). People's wallets (deposit
delivery, TON for gas, faucet) are not escrows: a transfer from such a wallet to the operator is a top-up, not a return.

Daily totals (UTC) - table gas_days: cost (nano-TON; may be negative on a day when more came back than went
out), topups, number of transactions, end-of-day balance. Cursor (lt of the last counted transaction) - system_state
"gas_ledger"; page totals, new addresses and the cursor are written in one DB transaction - a retry after a failure
does not double count. Computed by the watcher (app/watcher.py) every GAS_LEDGER_POLL seconds.

GRAM left in cancelled escrows (0.15 TON forever) and TON for gas to customers are already included in this cost;
the report shows them as a separate "of which" line.
"""
import asyncio
import os
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.chain.client import get_network
from app.models import GasDay, OperatorPeer, SystemState

STATE_KEY = "gas_ledger"
PAGE = 256
MAX_PAGES = 40           # per pass (the rest - in the next one)
POLL = int(os.getenv("GAS_LEDGER_POLL", "600"))
OP_PLAIN = (None, "0x00000000")   # no body / text comment
ESCROW_OP_PREFIX = "0x4553"        # escrow command opcode (InitEscrow 0x45530001, Release, Refund, Cancel...)
BASES = {"testnet": "https://testnet.toncenter.com/api/v3", "mainnet": "https://toncenter.com/api/v3"}


def _norm(addr: str | None) -> str | None:
    return addr.upper() if addr else None


def tx_delta(tx: dict) -> int:
    """How much the wallet balance changed in the transaction (nano-TON)."""
    in_msg = tx.get("in_msg") or {}
    out = sum(int(m.get("value") or 0) + int(m.get("fwd_fee") or 0) for m in tx.get("out_msgs") or [])
    return int(in_msg.get("value") or 0) - out - int(tx.get("total_fees") or 0)


def classify(tx: dict, peers: set[str]) -> dict:
    """Pure function (tests): {day, delta, cost, topup, new_peers} for one operator wallet transaction.
    cost - how much was spent (nano-TON, negative - returned); topup - how much came in as a top-up."""
    in_msg = tx.get("in_msg") or {}
    outs = tx.get("out_msgs") or []
    delta = tx_delta(tx)
    src = _norm(in_msg.get("source"))
    is_topup = bool(src) and not in_msg.get("bounced") and in_msg.get("opcode") in OP_PLAIN and src not in peers
    new_peers = {_norm(m["destination"]) for m in outs if m.get("destination") and not m.get("bounced")
                 and (m.get("opcode") or "").lower().startswith(ESCROW_OP_PREFIX)}
    return {
        "day": datetime.utcfromtimestamp(int(tx["now"])).date(),
        "cost": 0 if is_topup else -delta,
        "topup": delta if is_topup else 0,
        "delta": delta,
        "new_peers": new_peers,
    }


def summarize(txs: list[dict], peers: set[str], balance: int = 0) -> tuple[dict, set[str], int]:
    """Page totals per day, new addresses and the balance after the page (balance - before it).
    peers is extended as we go (transaction order matters)."""
    days: dict = {}
    added: set[str] = set()
    for tx in txs:
        r = classify(tx, peers)
        balance += r["delta"]
        d = days.setdefault(r["day"], {"cost": 0, "topups": 0, "txs": 0, "balance_end": None})
        d["cost"] += r["cost"]
        d["topups"] += r["topup"]
        d["txs"] += 1
        d["balance_end"] = balance
        fresh = r["new_peers"] - peers
        peers |= fresh
        added |= fresh
    return days, added, balance


async def _fetch(http: httpx.AsyncClient, operator_raw: str, after_lt: int) -> list[dict]:
    params = {"account": operator_raw, "start_lt": after_lt + 1, "sort": "asc", "limit": PAGE, "offset": 0}
    for attempt in range(4):
        r = await http.get("/transactions", params=params)
        if r.status_code == 429 or r.status_code >= 500:
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json().get("transactions", [])
    r.raise_for_status()
    return []


async def scan(session_maker, operator_raw: str, http: httpx.AsyncClient | None = None) -> int:
    """Count new transactions. Returns how many were counted."""
    own = http is None
    if own:
        key = os.getenv("TONCENTER_API_KEY", "").strip()
        http = httpx.AsyncClient(base_url=BASES[get_network()], headers={"X-API-Key": key} if key else {},
                                 timeout=30)
    total = 0
    try:
        async with session_maker() as db:
            peers = set((await db.execute(select(OperatorPeer.address))).scalars())
            state = await db.get(SystemState, STATE_KEY)
            cursor = int((state.value or {}).get("lt", 0)) if state else 0
            balance = int((state.value or {}).get("balance", 0)) if state else 0
        for _ in range(MAX_PAGES):
            txs = await _fetch(http, operator_raw, cursor)
            txs = [t for t in txs if int(t["lt"]) > cursor]
            if not txs:
                break
            days, added, balance = summarize(txs, peers, balance)
            cursor = max(int(t["lt"]) for t in txs)
            async with session_maker() as db:
                for day, d in days.items():
                    stmt = pg_insert(GasDay).values(day=day, cost=d["cost"], topups=d["topups"], txs=d["txs"],
                                                    balance_end=d["balance_end"])
                    upd = {"cost": GasDay.cost + stmt.excluded.cost, "topups": GasDay.topups + stmt.excluded.topups,
                           "txs": GasDay.txs + stmt.excluded.txs, "balance_end": stmt.excluded.balance_end}
                    await db.execute(stmt.on_conflict_do_update(index_elements=["day"], set_=upd))
                if added:
                    await db.execute(pg_insert(OperatorPeer).values([{"address": a} for a in added])
                                     .on_conflict_do_nothing())
                value = {"lt": cursor, "balance": balance, "synced_at": datetime.utcnow().isoformat()}
                await db.execute(pg_insert(SystemState).values(key=STATE_KEY, value=value, updated_at=datetime.utcnow())
                                 .on_conflict_do_update(index_elements=["key"],
                                                        set_={"value": value, "updated_at": datetime.utcnow()}))
                await db.commit()
            total += len(txs)
            if len(txs) < PAGE:
                break
        if total == 0:   # no new transactions - still record that we checked
            async with session_maker() as db:
                state = await db.get(SystemState, STATE_KEY)
                value = {**((state.value or {}) if state else {}), "synced_at": datetime.utcnow().isoformat()}
                await db.execute(pg_insert(SystemState).values(key=STATE_KEY, value=value, updated_at=datetime.utcnow())
                                 .on_conflict_do_update(index_elements=["key"],
                                                        set_={"value": value, "updated_at": datetime.utcnow()}))
                await db.commit()
    finally:
        if own:
            await http.aclose()
    return total

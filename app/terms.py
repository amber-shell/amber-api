"""Deal terms: the human-readable number and the terms fingerprint (hash).

The fingerprint is the SHA-256 of the canonical JSON of the deal terms. Change a single character of the terms -
and the whole fingerprint changes. It is shown to both parties, written to the log on consent
to the terms and written into the escrow contract as `termsHash`: the blockchain
records forever on which terms the parties agreed.

IMPORTANT: the canonical JSON format must not change for already created deals - otherwise old fingerprints
will stop matching. If the format needs to change, bump TERMS_FORMAT_VERSION and compute old
deals with the old format.

Format versions (the number is stored in the deal, column deals.terms_version):
    1 - without a delivery form.
    2 - + "delivery_fields" - captions of fields the executor must fill in on delivery.
    3 - (GROW-01, deal from the executor): instead of "customer_telegram_id" - "created_by"
        (customer / executor) and "creator_telegram_id": the creator sets the terms, the other party is not known yet.
    4 - (spec as a file): + "attachment" - {name, size, sha256} of the attached PDF or null. The file cannot be
        swapped: another file - another sha256 - another terms fingerprint (and it is recorded in the escrow).
    5 - (MON-01, contract v3, fee on top): + "fee_units" (exact fee) and "payout_units"
        (what the executor receives - whole USDT); "amount_units" - the customer's deposit = payout + fee.
        All three numbers explicitly: the parties agree to exactly "the executor receives X, the customer deposits X + fee".
    6 - (service by link): + "customer_brief" - the client's order description, an empty string for deals without it.
        The executor confirms the order after reading the description - so it is part of the contract. Links to the
        client's materials are NOT part of the terms (their content can be swapped);
        they are written to the order log and to deals.customer_materials.
    7 - + "customer_attachment" - {name, size, sha256} of the PDF the client attached to the order (their spec),
        or null. Like the executor's file (v4): another file - another terms fingerprint.
"""
import hashlib
import json
from datetime import datetime
from decimal import Decimal

TERMS_FORMAT_VERSION = 7
USDT_UNITS = 10 ** 6


def to_units(amount) -> int:
    """USDT -> integer minimal units (6 decimals). 900 -> 900000000."""
    return int((Decimal(amount) * USDT_UNITS).to_integral_value())


def format_deal_number(number: int | None, created_at: datetime | None) -> str | None:
    """Human-readable number: AS-2026-000123."""
    if number is None or created_at is None:
        return None
    return f"AS-{created_at.year}-{number:06d}"


def canonical_terms(
    *,
    deal_id: str,
    number: int,
    created_at: datetime,
    customer_id: str | None = None,
    title: str,
    description: str | None,
    acceptance_criteria: list[str],
    amount,
    fee_bps: int,
    work_days: int,
    delivery_fields: list[str] | None = None,
    version: int = TERMS_FORMAT_VERSION,
    created_by: str = "customer",
    creator_id: str | None = None,
    attachment: dict | None = None,
    fee_amount=None,
    customer_brief: str | None = None,
    customer_attachment: dict | None = None,
) -> dict:
    """Everything the parties agree to. The other party is not here: at creation it is not known yet,
    its consent to these terms is recorded as a separate log event.
    v1/v2 - the creator is always the customer (customer_id); v3 - created_by + creator_id; v5 - exact fee fee_amount
    (amount - the deposit)."""
    if version not in (1, 2, 3, 4, 5, 6, 7):
        raise ValueError(f"unknown terms format version {version}")
    if version >= 5 and fee_amount is None:
        raise ValueError("format 5 requires the exact fee fee_amount")
    if version >= 3 and created_by not in ("customer", "executor"):
        raise ValueError(f"unknown creator role {created_by}")
    terms = {
        "v": version,
        "deal_id": deal_id,
        "number": format_deal_number(number, created_at),
        "created_at": created_at.isoformat() + "Z",
        "title": title,
        "description": description or "",
        "acceptance_criteria": list(acceptance_criteria),
        "currency": "USDT",
        "amount_units": str(to_units(amount)),
        "fee_bps": fee_bps,
        "work_days": work_days,
    }
    if version >= 3:
        terms["created_by"] = created_by
        terms["creator_telegram_id"] = creator_id
    else:
        terms["customer_telegram_id"] = customer_id
    if version >= 2:
        terms["delivery_fields"] = list(delivery_fields or [])
    if version >= 4:
        terms["attachment"] = ({"name": attachment["name"], "size": int(attachment["size"]),
                                "sha256": attachment["sha256"]} if attachment else None)
    if version >= 5:
        terms["fee_units"] = str(to_units(fee_amount))
        terms["payout_units"] = str(to_units(amount) - to_units(fee_amount))
    if version >= 6:
        terms["customer_brief"] = customer_brief or ""
    if version >= 7:
        a = customer_attachment
        terms["customer_attachment"] = ({"name": a["name"], "size": int(a["size"]), "sha256": a["sha256"]}
                                        if a else None)
    return terms


def compute_terms_hash(terms: dict) -> str:
    """SHA-256 (hex, 64 characters) of the canonical JSON: keys sorted, no whitespace, UTF-8."""
    raw = json.dumps(terms, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

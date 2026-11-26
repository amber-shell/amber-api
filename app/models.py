import uuid
from datetime import datetime
from decimal import Decimal

from datetime import date

from sqlalchemy import (
    String, Numeric, Date, DateTime, Text, ForeignKey, Integer, BigInteger, Boolean, JSON, Sequence, Index,
    UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# Deal sequence number for people (AS-2026-000123). The sequence is created by an Alembic migration
# (autogenerate does not see it - check migrations by hand when changing it).
DEAL_NUMBER_SEQ = Sequence("deal_number_seq", metadata=Base.metadata)


class User(Base):
    __tablename__ = "users"

    telegram_id: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    first_name: Mapped[str | None] = mapped_column(String, nullable=True)
    username: Mapped[str | None] = mapped_column(String, nullable=True)
    photo_url: Mapped[str | None] = mapped_column(String, nullable=True)

    # Wallet for payouts and refunds (connected via TON Connect)
    wallet_address: Mapped[str | None] = mapped_column(String, nullable=True)
    wallet_bound_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Consent to the service rules: which version was accepted and when.
    # A version older than the current one (app/legal.py) - the rules window is shown again.
    terms_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Bot message language (app/bot_texts.py): language_code - from Telegram (updated on every
    # visit); language - the choice in Profile ('en' | 'ru'), NULL = "System" (as in Telegram).
    language_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    language: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # Addressed deal: personal link code (startapp=invite_<code>). Not the Telegram ID -
    # so the link does not reveal the ID and can be changed (the old one stops working). NULL - not issued yet.
    invite_code: Mapped[str | None] = mapped_column(String(24), nullable=True, unique=True, index=True)
    # GROW-03 (app/sources.py): the FIRST source - where the person first opened AmberShell from.
    # source: ref | deal | invite | passport | direct | other (NULL - came before sources were tracked); source_label - the
    # ref_<label> label, invite code or an unrecognised parameter; referred_by - who brought them (deal creator / owner
    # of the personal link); source_deal_id - via which deal's link they came. Written once and never changed.
    source: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    source_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_deal_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    referred_by: Mapped[str | None] = mapped_column(String, ForeignKey("users.telegram_id"), nullable=True, index=True)
    source_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Business analytics: when the person last opened AmberShell (updated at most once
    # per 5 minutes, app/analytics.py). NULL - has not visited since the mark appeared.
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # GROW-05 "Deal passport" (app/passport.py): a public page with deal facts.
    # Hidden by default - the person enables it in Profile. passport_code - link code (startapp=passport_<code>
    # and the web page /passport/<code>); issued on first enable and never changes. Hidden - the link shows nothing.
    passport_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    passport_code: Mapped[str | None] = mapped_column(String(24), nullable=True, unique=True, index=True)
    passport_changed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    customer_deals: Mapped[list["Deal"]] = relationship("Deal", foreign_keys="Deal.customer_id", back_populates="customer")
    executor_deals: Mapped[list["Deal"]] = relationship("Deal", foreign_keys="Deal.executor_id", back_populates="executor")


class WalletChallenge(Base):
    """One-time payload for ton_proof: issued by the server, signed by the wallet when connecting via TON Connect.
    Bound to the Telegram user, lives 10 minutes, consumed exactly once (DELETE ... RETURNING)."""
    __tablename__ = "wallet_challenges"

    payload: Mapped[str] = mapped_column(String(64), primary_key=True)
    telegram_id: Mapped[str] = mapped_column(String, ForeignKey("users.telegram_id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class Deal(Base):
    __tablename__ = "deals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, index=True, default=lambda: str(uuid.uuid4()))
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)  # from DEAL_NUMBER_SEQ

    # --- Deal terms. NEVER change after creation (there is intentionally no edit endpoint):
    # both parties agree to them, and their terms_hash fingerprint later goes into the contract.
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    acceptance_criteria: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # list of strings
    # DEPOSIT: what the customer deposits and what is recorded in the escrow (USDT has 6 decimals). See app/money.py.
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    fee_bps: Mapped[int] = mapped_column(Integer, default=100)                # 100 = 1%, fixed at creation
    # MON-01, fee on top (contract v3): the exact fee; the executor receives amount - fee_amount (whole USDT).
    # NULL - old deals: the fee is taken from the amount, fee = amount x fee_bps // 10000.
    fee_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    work_days: Mapped[int] = mapped_column(Integer, nullable=False)           # work days, counted from the deposit
    terms_hash: Mapped[str] = mapped_column(String(64), nullable=False)       # SHA-256, see app/terms.py
    # Terms format version used for terms_hash (app/terms.py). Old deals - 1.
    terms_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    # Delivery form (v2): captions of fields the executor must fill in on delivery. None for old deals (= []).
    delivery_fields: Mapped[list | None] = mapped_column(JSON, nullable=True)

    status: Mapped[str] = mapped_column(String(32), default="created", index=True)

    # GROW-01 "deal from the executor" (invoice): who created the deal - customer or executor. The creator sets the terms,
    # shares the link and confirms the responder (the "invitee"). Old deals - customer.
    created_by: Mapped[str] = mapped_column(String(16), nullable=False, default="customer",
                                            server_default=text("'customer'"))
    # The customer is unknown until someone responds to the executor's "invoice" (created_by = executor) -> may be NULL
    customer_id: Mapped[str | None] = mapped_column(String, ForeignKey("users.telegram_id"), nullable=True)
    executor_id: Mapped[str | None] = mapped_column(String, ForeignKey("users.telegram_id"), nullable=True)
    # Addressed deal: created via an invite link, the other party (the addressee) is known immediately and stored as the
    # invitee. Only the addressee can respond, and their consent immediately = "Accepted" (the creator already chose them).
    addressed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Spec as a file: the PDF attached to the terms. {name, size, sha256, file_id, file_unique_id}; name/size/sha256
    # are part of the terms fingerprint (format v4), file_id - where the file is in Telegram (service channel). None - no file.
    attachment: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Service by link: a deal that is a service order. Created straight as "Responded" (requested) with the client as
    # customer; an order declined by the executor is closed (cancelled), not opened to strangers.
    service_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("services.id"), nullable=True, index=True)
    # The client's order description (part of the terms, format v6) and links to their materials ([{label, value}];
    # NOT part of the terms - content behind a link can be swapped; a copy is in the request event log). Never change.
    customer_brief: Mapped[str | None] = mapped_column(Text, nullable=True)
    customer_materials: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # The client's PDF for the order (their spec): {name, size, sha256, file_id, file_unique_id}; name/size/sha256 are in
    # the terms (v7)
    customer_attachment: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Address snapshot at accept time: exactly these go into the contract
    customer_wallet: Mapped[str | None] = mapped_column(String, nullable=True)
    executor_wallet: Mapped[str | None] = mapped_column(String, nullable=True)
    escrow_address: Mapped[str | None] = mapped_column(String, nullable=True)   # raw "0:<hex>", computed on accept
    # Escrow mirror: the contract state (0..5, like STATE_* in escrow-types.tolk) - set only by the
    # worker/watcher from a blockchain read; None - no escrow (simulate mode or before accept).
    escrow_state: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Escrow emergency deadline (unix time, uint32 -> BigInteger: Integer in Postgres ends in 2038).
    # Invariant: >= the latest active deal deadline + 30 days.
    emergency_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Target emergency deadline (what is NEEDED). The extend_emergency operation only tells the worker
    # "sync the escrow with the target" - the worker takes the latest value at send time. emergency_at - what is in the escrow now.
    emergency_target: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Escrow code version (app/chain/escrow_contract.ESCROW_VERSIONS), set on "Accept". NULL - escrows created
    # before v3.3, all version 0.2.0. The backend must know every version while deals live on it.
    escrow_version: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # (v3, SEC-14) Emergency deadline cap: original + one year. The escrow will not move the deadline beyond it; NULL - v2
    # (no cap).
    emergency_cap: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deposit_tx_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    release_tx_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # SEC-15: deal AML results by context - {"accept": {...}, "deposit": {...}, "payout": {...}},
    # each {at, level, items[{role, address, display, level, codes, findings, check_id}]} (app/aml_flow.py).
    # Visible to staff only (Control); NULL - not checked yet.
    aml: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Deadlines
    deposit_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    review_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    review_reminded: Mapped[bool] = mapped_column(Boolean, default=False)
    # Work deadline: the "Funded" moment + work_days, moved by extensions
    work_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Start deadline: "Funded" + 24 h. If the executor did not start, the customer can
    # refund with a button (no dispute and no waiting for the work deadline). Stage: 0 - nothing, 1 - reminder 6 h before,
    # 2 - deadline passed (messages sent)
    start_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    start_reminder_stage: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # Which work deadline reminder was already sent: 0 - none, 1 - "less than 3 days", 2 - "less than a day", 3 - "deadline passed"
    work_reminder_stage: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # Executor's extension request awaiting the customer's answer (one at a time); None - no request
    extension_request_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    extension_request_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    extension_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # How many times the work was returned for revision (at most 2, then only "Accept" or "Dispute")
    revision_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # "Refund" (status refund_requested): until when the executor may respond (48 h), then - refund
    refund_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    refund_reminded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Dispute. dispute_opened_at is not None - the deal had a dispute (arbiters see it also after the decision).
    dispute_opened_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dispute_opened_by: Mapped[str | None] = mapped_column(String(16), nullable=True)   # customer / executor
    # Dispute review deadline for the arbiter (30 days, the arbiter may extend)
    dispute_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Reminder to the arbiter about the review deadline: 0 - none, 1 - "less than 3 days", 2 - "deadline passed"
    dispute_reminder_stage: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # Which arbiter took the case ("Take the case" button); None - the case is free
    arbiter_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # When the "less than 7 days until the disputed deal's emergency deadline" alarm was last raised (at most once a day)
    emergency_alarmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    status_changed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    customer: Mapped["User | None"] = relationship("User", foreign_keys=[customer_id], back_populates="customer_deals")
    executor: Mapped["User | None"] = relationship("User", foreign_keys=[executor_id], back_populates="executor_deals")


class Upload(Base):
    """An uploaded PDF (spec as a file). The file itself is stored in Telegram - the bot sent it to a private service
    channel (FILES_CHANNEL_ID); only the file_id and the fingerprint are here. The upload happens BEFORE the deal is
    created (the file fingerprint is part of the terms), so deal_id is empty at first; one file - one deal. Unused uploads
    are harmless."""
    __tablename__ = "uploads"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_id: Mapped[str] = mapped_column(String, ForeignKey("users.telegram_id"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    file_id: Mapped[str] = mapped_column(Text)
    file_unique_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deal_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("deals.id"), nullable=True, index=True)
    # Service by link: the file is attached to the service (and copied into every order deal). A used upload has deal_id
    # or service_id.
    service_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("services.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Service(Base):
    """Service by link: the executor describes a service once (the same fields as deal terms)
    and posts the link startapp=offer_<code> in a channel or profile. Each client following the link creates THEIR OWN
    deal - a copy of the terms with its own number and fingerprint (Deal.service_id); the executor confirms each order.
    A service is NOT editable (every order has exactly the terms the client agreed to): only pause / close / "create
    similar". app/services.py."""
    __tablename__ = "services"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    code: Mapped[str] = mapped_column(String(24), unique=True, index=True)       # link code offer_<code>
    owner_id: Mapped[str] = mapped_column(String, ForeignKey("users.telegram_id"), index=True)   # executor
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    acceptance_criteria: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    delivery_fields: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    payout_amount: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)   # what the executor receives
    fee_bps: Mapped[int] = mapped_column(Integer, nullable=False)                    # fee on top, at creation time
    work_days: Mapped[int] = mapped_column(Integer, nullable=False)
    attachment: Mapped[dict | None] = mapped_column(JSON, nullable=True)   # like Deal.attachment (with file_id)
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)   # how many orders in progress at once
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", index=True)  # active|paused|closed
    terms_hash: Mapped[str] = mapped_column(String(64), nullable=False)   # fingerprint of the service content (client consent)
    rules_version: Mapped[str | None] = mapped_column(String(32), nullable=True)   # LEG-03: which rules were agreed to
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    status_changed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class DealEvent(Base):
    """Log: who did what and when. Both parties of the deal see it.

    Append-only: the code has no update or delete of entries - and it must stay that way.
    actor_id=None and actor_role='system' mean the system (timeout, blockchain watcher).
    """
    __tablename__ = "deal_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    deal_id: Mapped[str] = mapped_column(String(36), ForeignKey("deals.id"), index=True)
    actor_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Role at the time of the event: customer / executor / system / arbiter. Stored explicitly because the deal's
    # executor_id may change (decline), and the log must remember who was who.
    actor_role: Mapped[str] = mapped_column(String(16), default="system")
    action: Mapped[str] = mapped_column(String(32))
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)   # None for the create event
    to_status: Mapped[str] = mapped_column(String(32))
    # Details: terms_hash on consent, transaction hash, revision reason, extension length etc.
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Staff(Base):
    """Platform staff: one row = "person + role" (arbiter - disputes; dispatcher - Control section;
    deputy - may turn on the payout pause; analyst - Analytics). One person may have several roles - several rows.
    The owner (OWNER_TELEGRAM_ID in .env) is outside the table: has all roles and alone assigns and removes the others.

    Rows are never deleted: removal = removed_at/removed_by mark. Re-assignment - a new row.
    So the table itself is a log: who assigned and removed whom and when.
    """
    __tablename__ = "staff"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[str] = mapped_column(String, ForeignKey("users.telegram_id"), index=True)
    role: Mapped[str] = mapped_column(String(16), default="arbiter")
    added_by: Mapped[str] = mapped_column(String)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    removed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped["User"] = relationship("User")

    __table_args__ = (
        # One active role entry per person
        Index("uq_staff_active_role", "telegram_id", "role", unique=True,
              postgresql_where=text("removed_at IS NULL")),
    )


class ChainOperation(Base):
    """Operation for the operator worker: "for deal X do Y on the blockchain".

    Written IN THE SAME DB transaction as the deal status change: either everything is written or nothing.
    Executed only by the worker (the operator service - the only one with the key), strictly one at a time, in id order.
    A retry is safe: before sending the worker reads the escrow, and if the desired result is already there - it does not send.

    kind:   deploy | cancel | release | refund | extend_emergency | withdraw_ton | confirm_deposit | return_to_customer |
            retry_* | relay_deposit | gas_topup | faucet (the last one - without a deal)
    status: pending (waiting) -> sending (sending/sent, waiting for the result) -> done | failed | skipped
    """
    __tablename__ = "chain_operations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # NULL - an operation not tied to a deal (faucet on the dev environment)
    deal_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("deals.id"), index=True, nullable=True)
    kind: Mapped[str] = mapped_column(String(32))
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)        # e.g. {"new_emergency_at": ...}
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[str | None] = mapped_column(String(64), nullable=True)    # how it ended: ok / already_done / funded_first ...
    msg_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)  # hash of the external message of the last send
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    done_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        # Queue: the worker looks for unfinished operations in order
        Index("ix_chain_operations_active", "status", "id",
              postgresql_where=text("status IN ('pending', 'sending')")),
        # At most one unfinished operation of one kind per deal (protection against double "Accept"/"Cancel")
        Index("uq_chain_operations_active_kind", "deal_id", "kind", unique=True,
              postgresql_where=text("status IN ('pending', 'sending')")),
    )


class Incident(Base):
    """Control incident: a technical problem with money or
    an escrow noticed by the system (watcher, worker, timeouts loop).

    One open row per "deal + problem kind": if the problem recurs, there is no new row - seen_count and
    last_seen_at grow. Rows are never deleted (a log). Actions the system performed itself (e.g. returned a late
    deposit to the customer) are recorded already closed (resolved_by = None, auto = True) -
    so Control shows what was done without people.

    status: open -> resolved. assignee_id - who took it. details - data for a human (amounts, states,
    error text) and the list of owner actions (details["actions"]).
    """
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    deal_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("deals.id"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(40))
    severity: Mapped[str] = mapped_column(String(16))          # critical / warning / info
    status: Mapped[str] = mapped_column(String(16), default="open")
    auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    seen_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    assignee_id: Mapped[str | None] = mapped_column(String, nullable=True)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String, nullable=True)   # None = system
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_incidents_open", "status", "severity", postgresql_where=text("status = 'open'")),
        # At most one open row per "deal + kind" (for incidents without a deal uniqueness is enforced in code)
        Index("uq_incidents_open_deal_kind", "deal_id", "kind", unique=True,
              postgresql_where=text("status = 'open' AND deal_id IS NOT NULL")),
    )


class SystemState(Base):
    """Service "key -> value" marks: e.g. when the last daily digest was sent.
    Kept in the database, not in process memory, so that a container restart does not resend the digest."""
    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AmlCheck(Base):
    """AML check of a wallet address (SEC-15): one row - one real check against external sources
    (TonAPI, the OFAC list). A log: rows are never changed or deleted. A fresh row (expires_at in the future) serves
    as a cache - a repeated check of the same address does not spend TonAPI requests.

    level: green / yellow / red / unknown (a source did not respond). findings - what was found (code, level, details);
    sources - which sources were asked and whether they responded. Our block/allow list is not part of the cache: it is
    read on every check (a human may have changed it a minute ago)."""
    __tablename__ = "aml_checks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    address: Mapped[str] = mapped_column(String(70), index=True)         # raw form 0:<64 hex>, lowercase
    level: Mapped[str] = mapped_column(String(16))
    findings: Mapped[list | None] = mapped_column(JSON, nullable=True)
    sources: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    context: Mapped[str] = mapped_column(String(24))                      # binding / accept / deposit / payout / manual
    deal_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("deals.id"), nullable=True, index=True)
    telegram_id: Mapped[str | None] = mapped_column(String, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class AmlListEntry(Base):
    """Our address blocklist / allowlist (SEC-15). block - the address is always "red"; allow - a human reviewed
    a false alarm, the address is "green" whatever external sources say. Rows are never deleted: removal - removed_at
    (the table itself is a log: who added, who removed, why). One active entry per address."""
    __tablename__ = "aml_list"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    address: Mapped[str] = mapped_column(String(70), index=True)
    kind: Mapped[str] = mapped_column(String(8))                          # block / allow
    note: Mapped[str] = mapped_column(Text)
    added_by: Mapped[str | None] = mapped_column(String, nullable=True)   # None = system
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    removed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    removed_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("uq_aml_list_active", "address", unique=True, postgresql_where=text("removed_at IS NULL")),
    )


class ActivityDay(Base):
    """Business analytics: the person opened AmberShell on this day (UTC). One row per person per day -
    "active per day / week / month" for any past period are computed from it (a single last_seen_at mark is not enough
    for history: it remembers only the last visit). It cannot be reconstructed afterwards - so it is collected upfront."""
    __tablename__ = "activity_days"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    telegram_id: Mapped[str] = mapped_column(String, ForeignKey("users.telegram_id"), primary_key=True)


class MetricSample(Base):
    """Business analytics: samples not present in other tables. Currently one kind - `online`: every 5 minutes
    how many people keep the app open (WebSocket; the app closes the connection in the background), in extra -
    connections and the peak between samples. One row per (kind, sample time) - a repeat after restart does not duplicate."""
    __tablename__ = "metric_samples"
    __table_args__ = (UniqueConstraint("kind", "at", name="uq_metric_samples_kind_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32))
    at: Mapped[datetime] = mapped_column(DateTime)
    value: Mapped[int] = mapped_column(BigInteger)
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class GasDay(Base):
    """Business analytics: TON spent on gas per day (UTC) from the operator wallet history
    on the blockchain (app/gas_ledger.py). Amounts in nano-TON. cost may be negative (more came back that day
    than went out: e.g. escrows closed and returned their remaining GRAM). topups - top-ups by the owner."""
    __tablename__ = "gas_days"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    cost: Mapped[int] = mapped_column(BigInteger, default=0)
    topups: Mapped[int] = mapped_column(BigInteger, default=0)
    txs: Mapped[int] = mapped_column(Integer, default=0)
    balance_end: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class OperatorPeer(Base):
    """Addresses the operator wallet has ever sent TON to (raw, uppercase): an incoming transfer from such an address is
    a return (remaining escrow GRAM, change), not a top-up (app/gas_ledger.py)."""
    __tablename__ = "operator_peers"

    address: Mapped[str] = mapped_column(String(80), primary_key=True)

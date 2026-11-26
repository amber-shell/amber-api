from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator

Criterion = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
# Delivery form field caption ("Link to the mockup", "Repository", "Tracking number")
FieldLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
# Delivery form field value: usually a link, but may be a tracking number - so just a non-empty string.
# The frontend makes only http(s) links clickable (otherwise a javascript: link could execute code).
FieldValue = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]

MAX_LIST = 20          # acceptance criteria and form fields - up to 20 (like criteria)
MAX_EXTRA_LINKS = 10   # extra executor links beyond the form


class TermsFields(BaseModel):
    """Terms fields - shared by a deal and a service by link."""
    title: str = Field(..., min_length=3, max_length=255)
    description: str | None = Field(None, max_length=5000)
    # Acceptance criteria: the arbiter compares "what was promised" and "what was delivered" against them
    acceptance_criteria: list[Criterion] = Field(..., min_length=1, max_length=MAX_LIST)
    # Decimal, not float: money without rounding errors; USDT has at most 6 decimals
    amount: Decimal = Field(..., gt=0, max_digits=20, decimal_places=6)
    work_days: int = Field(..., ge=1, le=365)
    # Delivery form: fields the executor must fill in on delivery (there may be none).
    # Part of the deal terms and the terms_hash fingerprint (terms format v2).
    delivery_fields: list[FieldLabel] = Field(default_factory=list, max_length=MAX_LIST)
    # Spec as a file: upload id from POST /api/files (the PDF is already in Telegram, its fingerprint goes into the terms)
    attachment_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=36, max_length=36)] | None = None
    # LEG-03: the creator confirmed the deal is not on the prohibited list (the list is on the create screen and in the rules).
    # Without confirmation the deal is not created (400 prohibited_ack_required); the rules version goes to the log.
    prohibited_ack: bool = False

    @field_validator("title")
    @classmethod
    def strip_title(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 3:
            raise ValueError("title is too short")
        return v


class DealCreate(TermsFields):
    # GROW-01: who creates it - the customer or the executor ("invoice")
    created_by: Literal["customer", "executor"] = "customer"
    # Addressed deal: code from the "Deal with me" invite link - the other party is known immediately
    invite_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=4, max_length=24,
                                                   pattern=r"^[A-Za-z0-9_-]+$")] | None = None


class ServiceCreate(TermsFields):
    """Service by link: created by the executor, amount - what they receive per order (whole USDT).
    A service has no acceptance criteria: the client writes them when ordering, together with their spec.
    The service PDF (attachment_id) is "About the service", a detailed description from the executor, not a spec."""
    acceptance_criteria: list[Criterion] = Field(default_factory=list, max_length=0)
    # How many orders the executor takes on at once; None - unlimited
    capacity: int | None = Field(None, ge=1, le=100)


class ServiceStatusBody(BaseModel):
    status: Literal["active", "paused", "closed"]


class ExtraLink(BaseModel):
    """Extra executor link beyond the form (optional)."""
    label: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    value: FieldValue


MAX_MATERIALS = 10   # links to the client's materials in a service order


class ServiceOrderBody(BaseModel):
    # Fingerprint of the service shown to the client: the order = consent to exactly this text
    terms_hash: Annotated[str, StringConstraints(strip_whitespace=True, min_length=64, max_length=64)]
    # Order description - required (empty -> 400 brief_required), part of the deal terms (format v6)
    brief: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    # The client writes the acceptance criteria: at least one (empty -> 400 criteria_required), no links
    criteria: list[Criterion] = Field(default_factory=list, max_length=MAX_LIST)
    # Links from the client (anything useful to the executor) - into the order log, not into the terms
    materials: list[ExtraLink] = Field(default_factory=list, max_length=MAX_MATERIALS)
    # The client's PDF (their spec): upload id from POST /api/files - part of the deal terms (format v7)
    attachment_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=36, max_length=36)] | None = None


class WorkSubmission(BaseModel):
    """What was delivered: required text + values of all form fields (in order) + own links."""
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    fields: list[FieldValue] = Field(default_factory=list, max_length=MAX_LIST)
    extra_links: list[ExtraLink] = Field(default_factory=list, max_length=MAX_EXTRA_LINKS)


MAX_STATEMENT_LINKS = 5   # links in one dispute statement


class DealActionPayload(BaseModel):
    """Body of POST /api/deals/{id}/{action}.

    - request, accept: terms_hash - fingerprint of the terms the client showed to the user (explicit consent);
    - extend, request_extension: days - by how many days to extend the work deadline; request_extension: reason;
    - decline_extension: reason (optional);
    - submit: work - what was delivered;
    - dispute: reason; resolve_release / resolve_refund: reason - justification of the arbiter's decision;
    - statement: text + links (a party's dispute statement); ask_question: text + addressee;
    - extend_review: days; assign_case: arbiter_id.
    """
    terms_hash: str | None = None
    days: int | None = Field(None, ge=1, le=365)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    work: WorkSubmission | None = None
    text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
    links: list[ExtraLink] = Field(default_factory=list, max_length=MAX_STATEMENT_LINKS)
    addressee: Literal["customer", "executor", "both"] | None = None
    arbiter_id: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)] | None = None


class TonProofDomain(BaseModel):
    lengthBytes: int = Field(ge=0, le=128)
    value: str = Field(max_length=128)


class TonProofData(BaseModel):
    """proof from TON Connect (connectItems.tonProof.proof) + the wallet state_init (account.walletStateInit)."""
    timestamp: int = Field(ge=0)          # the wallet may send it as a string - pydantic converts it to a number
    domain: TonProofDomain
    signature: str = Field(max_length=200)
    payload: str = Field(max_length=128)
    state_init: str = Field(max_length=8000)


class WalletProofBody(BaseModel):
    """Wallet connection with ton_proof."""
    address: str = Field(max_length=100)          # account.address, raw "0:..."
    network: str = Field(max_length=16)           # account.chain: "-239" mainnet / "-3" testnet
    public_key: str | None = Field(default=None, max_length=64)
    proof: TonProofData


class DepositWalletInfo(BaseModel):
    """Wallet info from TON Connect (wallet.device) - for logs and diagnostics only."""
    app_name: str | None = Field(default=None, max_length=64)
    app_version: str | None = Field(default=None, max_length=32)
    platform: str | None = Field(default=None, max_length=32)
    features: list | None = Field(default=None, max_length=20)


class DepositRequestBody(BaseModel):
    """Prepare a deposit transfer. mode: sign - signature without sending (the worker delivers),
    send - the customer sends the transfer (a wallet without SignMessage)."""
    wallet: DepositWalletInfo | None = None
    mode: Literal["sign", "send"] = "sign"
    # Which wallet pays: the deal wallet or the confirmed (ton_proof)
    # profile wallet. Empty - the deal wallet. Refunds still go to the wallet recorded in the escrow.
    payer: str | None = Field(None, max_length=100)


class DepositSignedBody(BaseModel):
    """A transfer signed by the wallet via signMessage (internalBoc, base64)."""
    internal_boc: str = Field(min_length=8, max_length=12000)
    wallet: DepositWalletInfo | None = None
    payer: str | None = Field(None, max_length=100)


class LanguagePref(BaseModel):
    """Language from Profile (for bot messages): system - as in Telegram."""
    language: Literal["system", "en", "ru"]


class PassportPref(BaseModel):
    """GROW-05: show the deal passport (true) or hide it (false)."""
    public: bool


class TermsAccept(BaseModel):
    """Accept the service rules: the version shown to the user (must match the current one)."""
    version: str = Field(min_length=1, max_length=32)


class StaffAdd(BaseModel):
    """The owner grants a role to a staff member by Telegram ID (a number). Roles - app/staff.py (a person may have several)."""
    telegram_id: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\d{1,20}$")]
    role: Literal["arbiter", "dispatcher", "deputy", "analyst"] = "arbiter"


class DevShift(BaseModel):
    """Time machine (ENV=dev only): fast-forward the deal deadlines by N hours."""
    hours: int = Field(..., ge=1, le=24 * 60)


class DealResponse(BaseModel):
    id: str
    number: str
    title: str
    status: str
    share_link: str
    terms_hash: str
    addressed: bool = False

"""Shared typed contracts and state transition rules for the Phase 3 Risk Desk workflow.

Conventions:
- IDs are UUIDs.
- Timestamps are timezone-aware UTC (``ensure_utc`` rejects naive datetimes).
- Business dates use ``Asia/Ho_Chi_Minh`` (ICT, UTC+07:00).
- Margin ratios are exact ``Decimal`` percentage points in ``[0, 50]``.
- Monetary amounts are exact integer VND (never floats).
- Every child entity carries ``workspace_id`` so callers never join on ``id`` alone.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
import math
import re
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

UTC = timezone.utc
try:
    VN_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
except ZoneInfoNotFoundError:  # pragma: no cover - fallback when tzdata is unavailable
    VN_TIMEZONE = timezone(timedelta(hours=7))  # type: ignore[assignment]

MIN_RATIO_PCT = Decimal("0")
MAX_RATIO_PCT = Decimal("50")
ALLOWED_EXCHANGES: tuple[str, ...] = ("HOSE", "HNX", "UPCoM")
ExchangeCode = Literal["HOSE", "HNX", "UPCoM"]
EXPORT_SCHEMA_VERSION = "desk-export/1"
SYSTEM_ACTOR_ID = UUID("00000000-0000-0000-0000-000000000001")
VISITOR_ACTOR_ID = UUID("00000000-0000-0000-0000-000000000002")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# Scalar validators & date/time helpers
# ---------------------------------------------------------------------------
def ensure_utc(value: datetime) -> datetime:
    """Validate that ``value`` is timezone-aware and normalize it to UTC."""
    if not isinstance(value, datetime):
        raise ValueError(f"Expected datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamp must be timezone-aware UTC; naive datetimes are rejected")
    return value.astimezone(UTC)


def today_vn(now: datetime | None = None) -> date:
    """Return the ``Asia/Ho_Chi_Minh`` business date for ``now`` (default: current UTC)."""
    ts = datetime.now(UTC) if now is None else ensure_utc(now)
    return ts.astimezone(VN_TIMEZONE).date()


def validate_ratio_pct(value: Any) -> Decimal:
    """Parse and validate a margin ratio in percentage points ``[0, 50]``."""
    if isinstance(value, bool):
        raise ValueError("ratio_pct cannot be a boolean")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError("ratio_pct must be finite")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid decimal ratio_pct: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError("ratio_pct must be finite")
    if dec < MIN_RATIO_PCT or dec > MAX_RATIO_PCT:
        raise ValueError(f"ratio_pct must be within [{MIN_RATIO_PCT}, {MAX_RATIO_PCT}], got {dec}")
    return dec


def validate_probability(value: Any) -> Decimal | None:
    """Parse an optional probability in ``[0, 1]`` while preserving ``None``."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("probability cannot be a boolean")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError("probability must be finite")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid probability: {value!r}") from exc
    if not dec.is_finite() or dec < Decimal("0") or dec > Decimal("1"):
        raise ValueError(f"probability must be within [0, 1], got {dec}")
    return dec


def validate_vnd_amount(value: Any, *, allow_negative: bool = False) -> int:
    """Validate an integer VND monetary amount (rejects floats and booleans)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"VND monetary amount must be an integer, got {type(value).__name__}")
    if not allow_negative and value < 0:
        raise ValueError(f"VND monetary amount must be non-negative, got {value}")
    return value


def validate_finite_float_or_none(value: Any) -> float | None:
    """Validate an optional finite floating-point metric (e.g. LTV)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"Expected numeric value or None, got {type(value).__name__}")
    fval = float(value)
    if math.isnan(fval) or math.isinf(fval):
        raise ValueError("Metric must be finite (NaN/Infinity prohibited)")
    return fval


def validate_ticker(value: Any) -> str:
    """Normalize a stock ticker to stripped uppercase."""
    if not isinstance(value, str):
        raise ValueError("ticker must be a string")
    cleaned = value.strip().upper()
    if not cleaned:
        raise ValueError("ticker must be non-empty")
    return cleaned


def _non_empty_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be non-empty text")
    return value.strip()


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class WorkspaceKind(str, Enum):
    SYSTEM = "system"
    DEMO = "demo"


class DeskRole(str, Enum):
    MAKER = "maker"
    CHECKER = "checker"


class AuditActorRole(str, Enum):
    MAKER = "maker"
    CHECKER = "checker"
    VISITOR = "visitor"
    SYSTEM = "system"
    MAINTENANCE = "maintenance"


class PolicySourceKind(str, Enum):
    BOOTSTRAP = "bootstrap"
    APPROVED_BATCH = "approved_batch"
    CLONED_SYSTEM = "cloned_system"


class ProposalAction(str, Enum):
    CUT_RATIO = "cut_ratio"
    REMOVE = "remove"
    RESTORE = "restore"
    NO_CHANGE = "no_change"


class ProposalStatus(str, Enum):
    PROPOSED = "proposed"
    DECIDED = "decided"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPORTED = "exported"
    SUPERSEDED = "superseded"


ACTIVE_PROPOSAL_STATUSES: frozenset[ProposalStatus] = frozenset(
    {ProposalStatus.PROPOSED, ProposalStatus.DECIDED, ProposalStatus.SUBMITTED}
)


class DecisionAction(str, Enum):
    APPROVE = "approve"
    OVERRIDE = "override"


class BatchStatus(str, Enum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    INVALIDATED = "invalidated"
    EXPORTED = "exported"


class LoanBookSourceKind(str, Enum):
    SYNTHETIC = "synthetic"


class CallStatus(str, Enum):
    OK = "OK"
    MARGIN_CALL = "MARGIN_CALL"
    FORCE_SELL = "FORCE_SELL"
    DATA_MISSING = "DATA_MISSING"


class CallDataQuality(str, Enum):
    OK = "OK"
    DATA_MISSING = "DATA_MISSING"


class LtvBasis(str, Enum):
    APPROVED_COLLATERAL = "approved_collateral"


class ExportPackageKind(str, Enum):
    APPROVED_BATCH = "approved_batch"
    CALL_ONLY = "call_only"


class DeskJobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    PAUSED = "paused"


class TransitionKind(str, Enum):
    DECIDE_PROPOSAL = "decide_proposal"
    CREATE_BATCH = "create_batch"
    SUBMIT_BATCH = "submit_batch"
    REVIEW_BATCH = "review_batch"
    EDIT_MEMO = "edit_memo"
    SUBMIT_MEMO = "submit_memo"
    REVIEW_MEMO = "review_memo"


class MemoStatus(str, Enum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class MemoSourceKind(str, Enum):
    DETERMINISTIC_TEMPLATE = "deterministic_template"
    GEMINI = "gemini"
    MAKER_EDIT = "maker_edit"


# ---------------------------------------------------------------------------
# Workflow state transition rules (pure-Python, mirrors SQL invariants)
# ---------------------------------------------------------------------------
PROPOSAL_TRANSITIONS: dict[ProposalStatus, frozenset[ProposalStatus]] = {
    ProposalStatus.PROPOSED: frozenset({ProposalStatus.DECIDED, ProposalStatus.SUPERSEDED}),
    ProposalStatus.DECIDED: frozenset({ProposalStatus.SUBMITTED, ProposalStatus.DECIDED, ProposalStatus.SUPERSEDED}),
    ProposalStatus.SUBMITTED: frozenset(
        {ProposalStatus.APPROVED, ProposalStatus.REJECTED, ProposalStatus.SUPERSEDED}
    ),
    ProposalStatus.APPROVED: frozenset({ProposalStatus.EXPORTED}),
    ProposalStatus.REJECTED: frozenset(),
    ProposalStatus.EXPORTED: frozenset(),
    ProposalStatus.SUPERSEDED: frozenset(),
}

BATCH_TRANSITIONS: dict[BatchStatus, frozenset[BatchStatus]] = {
    BatchStatus.DRAFT: frozenset({BatchStatus.SUBMITTED, BatchStatus.INVALIDATED}),
    BatchStatus.SUBMITTED: frozenset({BatchStatus.APPROVED, BatchStatus.REJECTED, BatchStatus.INVALIDATED}),
    BatchStatus.APPROVED: frozenset({BatchStatus.EXPORTED}),
    BatchStatus.REJECTED: frozenset(),
    BatchStatus.INVALIDATED: frozenset(),
    BatchStatus.EXPORTED: frozenset(),
}

MEMO_TRANSITIONS: dict[MemoStatus, frozenset[MemoStatus]] = {
    MemoStatus.DRAFT: frozenset({MemoStatus.DRAFT, MemoStatus.SUBMITTED, MemoStatus.SUPERSEDED}),
    MemoStatus.SUBMITTED: frozenset({MemoStatus.APPROVED, MemoStatus.REJECTED}),
    MemoStatus.APPROVED: frozenset(),
    MemoStatus.REJECTED: frozenset({MemoStatus.DRAFT, MemoStatus.SUBMITTED, MemoStatus.SUPERSEDED}),
    MemoStatus.SUPERSEDED: frozenset(),
}


def can_transition_proposal(current: ProposalStatus, target: ProposalStatus) -> bool:
    """Return True if a proposal may transition directly from ``current`` to ``target``."""
    return target in PROPOSAL_TRANSITIONS[current]


def can_transition_batch(current: BatchStatus, target: BatchStatus) -> bool:
    """Return True if a batch may transition directly from ``current`` to ``target``."""
    return target in BATCH_TRANSITIONS[current]


def can_transition_memo(current: MemoStatus, target: MemoStatus) -> bool:
    """Return True if a daily memo may transition directly from ``current`` to ``target``."""
    return target in MEMO_TRANSITIONS[current]


def can_export_batch(batch_status: BatchStatus, policy_source_kind: PolicySourceKind) -> bool:
    """Only checker-approved (or already exported for retry) non-bootstrap batches may be exported."""
    return (
        batch_status in {BatchStatus.APPROVED, BatchStatus.EXPORTED}
        and policy_source_kind == PolicySourceKind.APPROVED_BATCH
    )


# ---------------------------------------------------------------------------
# Typed entity contracts
# ---------------------------------------------------------------------------
class DeskModel(BaseModel):
    """Immutable base contract forbidding unknown fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Workspace(DeskModel):
    id: UUID
    kind: WorkspaceKind
    created_at: datetime
    retired_at: datetime | None = None
    generation: int = Field(ge=1)
    current_policy_id: UUID | None = None
    source_run_id: UUID | None = None

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @field_validator("retired_at")
    @classmethod
    def _utc_retired(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)

    @model_validator(mode="after")
    def _system_never_retired(self) -> Workspace:
        if self.kind == WorkspaceKind.SYSTEM and self.retired_at is not None:
            raise ValueError("A system workspace cannot be retired")
        return self


class WorkspaceMember(DeskModel):
    workspace_id: UUID
    user_id: UUID
    role: DeskRole
    created_at: datetime | None = None

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)


class DeskRun(DeskModel):
    workspace_id: UUID
    id: UUID
    as_of: date
    input_hash: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    data_mode: str
    model_version: str
    config_hash: str
    created_at: datetime | None = None

    @field_validator("input_hash", "data_mode", "config_hash")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)


class PolicyVersion(DeskModel):
    workspace_id: UUID
    id: UUID
    version: int = Field(ge=1)
    parent_id: UUID | None = None
    batch_id: UUID | None = None
    as_of: date
    approved_by: UUID | None = None
    approved_at: datetime
    source_kind: PolicySourceKind

    @field_validator("approved_at")
    @classmethod
    def _utc_approved(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @model_validator(mode="after")
    def _approved_batch_requires_lineage(self) -> PolicyVersion:
        if self.source_kind == PolicySourceKind.APPROVED_BATCH:
            if self.batch_id is None or self.approved_by is None:
                raise ValueError("approved_batch policy versions require batch_id and approved_by")
        return self


class PolicyItem(DeskModel):
    workspace_id: UUID | None = None
    policy_id: UUID | None = None
    exchange: ExchangeCode
    ticker: str
    ratio_pct: Decimal
    reasons: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("ticker")
    @classmethod
    def _norm_ticker(cls, v: str) -> str:
        return validate_ticker(v)

    @field_validator("ratio_pct", mode="before")
    @classmethod
    def _valid_ratio(cls, v: Any) -> Decimal:
        return validate_ratio_pct(v)


class PolicySnapshot(DeskModel):
    version: PolicyVersion
    items: tuple[PolicyItem, ...]

    @model_validator(mode="after")
    def _items_belong_to_version(self) -> PolicySnapshot:
        seen: set[str] = set()
        for item in self.items:
            if item.workspace_id != self.version.workspace_id:
                raise ValueError("PolicyItem workspace_id must match PolicyVersion workspace_id")
            if item.policy_id != self.version.id:
                raise ValueError("PolicyItem policy_id must match PolicyVersion id")
            if item.ticker in seen:
                raise ValueError(f"Duplicate ticker in PolicySnapshot: {item.ticker}")
            seen.add(item.ticker)
        return self


class ProposalDraft(DeskModel):
    ticker: str
    exchange: ExchangeCode
    as_of: date
    base_policy_id: UUID
    action: ProposalAction
    current_ratio_pct: Decimal
    proposed_ratio_pct: Decimal
    p_ineligible_next: Decimal | None = None
    reasons: list[dict[str, Any]] = Field(default_factory=list)
    evidence_hash: str

    @field_validator("ticker")
    @classmethod
    def _norm_ticker(cls, v: str) -> str:
        return validate_ticker(v)

    @field_validator("current_ratio_pct", "proposed_ratio_pct", mode="before")
    @classmethod
    def _valid_ratio(cls, v: Any) -> Decimal:
        return validate_ratio_pct(v)

    @field_validator("p_ineligible_next", mode="before")
    @classmethod
    def _valid_prob(cls, v: Any) -> Decimal | None:
        return validate_probability(v)

    @field_validator("evidence_hash")
    @classmethod
    def _non_empty_hash(cls, v: str) -> str:
        return _non_empty_text(v, "evidence_hash")

    def to_rpc_row(self) -> dict[str, Any]:
        """Serialize into a canonical JSON-compatible payload for ``desk_refresh_proposals``."""
        return {
            "ticker": self.ticker,
            "exchange": self.exchange,
            "as_of": self.as_of.isoformat(),
            "base_policy_id": str(self.base_policy_id),
            "action": self.action.value,
            "current_ratio_pct": f"{self.current_ratio_pct:.2f}",
            "proposed_ratio_pct": f"{self.proposed_ratio_pct:.2f}",
            "p_ineligible_next": None if self.p_ineligible_next is None else f"{self.p_ineligible_next:.8f}",
            "reasons": self.reasons,
        }


class Proposal(DeskModel):
    workspace_id: UUID
    id: UUID
    ticker: str
    exchange: ExchangeCode
    as_of: date
    revision: int = Field(ge=1)
    supersedes_id: UUID | None = None
    base_policy_id: UUID
    run_id: UUID
    action: ProposalAction
    current_ratio_pct: Decimal
    proposed_ratio_pct: Decimal
    p_ineligible_next: Decimal | None = None
    reasons: list[Any] = Field(default_factory=list)
    status: ProposalStatus
    created_at: datetime | None = None
    updated_at: datetime | None = None
    superseded_at: datetime | None = None

    @field_validator("ticker")
    @classmethod
    def _norm_ticker(cls, v: str) -> str:
        return validate_ticker(v)

    @field_validator("current_ratio_pct", "proposed_ratio_pct", mode="before")
    @classmethod
    def _valid_ratio(cls, v: Any) -> Decimal:
        return validate_ratio_pct(v)

    @field_validator("p_ineligible_next", mode="before")
    @classmethod
    def _valid_prob(cls, v: Any) -> Decimal | None:
        return validate_probability(v)

    @field_validator("created_at", "updated_at", "superseded_at")
    @classmethod
    def _utc_optional(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)


class Decision(DeskModel):
    workspace_id: UUID
    id: UUID
    proposal_id: UUID
    proposal_revision: int = Field(ge=1)
    maker_id: UUID
    action: DecisionAction
    ratio_pct: Decimal
    reason: str | None = None
    created_at: datetime

    @field_validator("ratio_pct", mode="before")
    @classmethod
    def _valid_ratio(cls, v: Any) -> Decimal:
        return validate_ratio_pct(v)

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @model_validator(mode="after")
    def _override_requires_reason(self) -> Decision:
        if self.action == DecisionAction.OVERRIDE:
            if self.reason is None or not self.reason.strip():
                raise ValueError("Override decisions require a non-whitespace reason")
        return self


class Batch(DeskModel):
    workspace_id: UUID
    id: UUID
    maker_id: UUID
    base_policy_id: UUID
    run_id: UUID
    revision: int = Field(ge=1)
    status: BatchStatus
    checker_id: UUID | None = None
    checker_reason: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
    submitted_at: datetime | None = None
    reviewed_at: datetime | None = None
    exported_at: datetime | None = None

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @field_validator("updated_at", "submitted_at", "reviewed_at", "exported_at")
    @classmethod
    def _utc_optional(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)

    @model_validator(mode="after")
    def _no_self_check(self) -> Batch:
        if self.checker_id is not None and self.checker_id == self.maker_id:
            raise ValueError("checker_id must differ from maker_id (maker cannot check own batch)")
        return self


class BatchItem(DeskModel):
    workspace_id: UUID
    batch_id: UUID
    proposal_id: UUID
    decision_id: UUID


class LoanBook(DeskModel):
    workspace_id: UUID
    id: UUID
    as_of: date
    source_kind: LoanBookSourceKind = LoanBookSourceKind.SYNTHETIC
    seed: int
    accounts: list[dict[str, Any]]
    content_hash: str
    created_at: datetime | None = None

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)

    @field_validator("content_hash")
    @classmethod
    def _non_empty_hash(cls, v: str) -> str:
        return _non_empty_text(v, "content_hash")


class CallRow(DeskModel):
    account_id: str
    loan_vnd: int
    market_collateral_now_vnd: int
    approved_collateral_now_vnd: int
    approved_collateral_stress_vnd: int
    ltv_now: float | None
    ltv_stress: float | None
    market_ltv_now: float | None
    market_ltv_stress: float | None
    status_now: CallStatus
    status_stress: CallStatus
    shortfall_vnd: int
    newly_crossing: bool
    zero_capacity: bool
    data_quality: CallDataQuality
    missing_tickers: list[str] = Field(default_factory=list)

    @field_validator("account_id")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)

    @field_validator("missing_tickers", mode="before")
    @classmethod
    def _norm_missing_tickers(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if not isinstance(v, (list, tuple)):
            raise ValueError("missing_tickers must be a list of ticker symbols")
        return sorted({validate_ticker(tk) for tk in v})

    @field_validator(
        "loan_vnd",
        "market_collateral_now_vnd",
        "approved_collateral_now_vnd",
        "approved_collateral_stress_vnd",
        "shortfall_vnd",
        mode="before",
    )
    @classmethod
    def _int_vnd(cls, v: Any) -> int:
        return validate_vnd_amount(v)

    @field_validator("ltv_now", "ltv_stress", "market_ltv_now", "market_ltv_stress", mode="before")
    @classmethod
    def _finite_ltv(cls, v: Any) -> float | None:
        return validate_finite_float_or_none(v)

    @model_validator(mode="after")
    def _data_quality_and_status_invariants(self) -> CallRow:
        if self.data_quality == CallDataQuality.DATA_MISSING:
            if not self.missing_tickers:
                raise ValueError("DATA_MISSING CallRow must list at least one missing ticker")
            if self.status_now != CallStatus.DATA_MISSING or self.status_stress != CallStatus.DATA_MISSING:
                raise ValueError("Unpriced accounts (DATA_MISSING) must carry DATA_MISSING status, never OK/call")
            if any(
                m is not None
                for m in (self.ltv_now, self.ltv_stress, self.market_ltv_now, self.market_ltv_stress)
            ):
                raise ValueError("DATA_MISSING CallRow must not fabricate LTV metrics")
            if self.newly_crossing:
                raise ValueError("DATA_MISSING CallRow cannot set newly_crossing=True")
        else:
            if self.missing_tickers:
                raise ValueError("OK CallRow must have empty missing_tickers")
            if self.status_now == CallStatus.DATA_MISSING or self.status_stress == CallStatus.DATA_MISSING:
                raise ValueError("OK CallRow cannot have DATA_MISSING status")
        return self


class CallSnapshot(DeskModel):
    workspace_id: UUID
    id: UUID
    as_of: date
    policy_id: UUID
    book_id: UUID
    run_id: UUID
    data_mode: str
    rows: list[CallRow]
    content_hash: str
    ltv_basis: LtvBasis = LtvBasis.APPROVED_COLLATERAL
    stress_sessions: int = Field(default=1, ge=1)
    source_content_hash: str | None = None
    created_at: datetime | None = None

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)

    @field_validator("data_mode", "content_hash")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)

    @field_validator("stress_sessions", mode="before")
    @classmethod
    def _strict_stress_sessions(cls, v: Any) -> int:
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise ValueError(f"stress_sessions must be an integer >= 1, got {v!r}")
        return v

    @field_validator("source_content_hash")
    @classmethod
    def _optional_source_hash(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _non_empty_text(v, "source_content_hash")

    @property
    def warning_rows(self) -> list[CallRow]:
        """Return priced accounts breached now or under stress."""
        return [
            r
            for r in self.rows
            if r.data_quality == CallDataQuality.OK
            and (r.status_now != CallStatus.OK or r.status_stress != CallStatus.OK)
        ]

    @property
    def data_missing_rows(self) -> list[CallRow]:
        """Return accounts held in the separate DATA_MISSING group."""
        return [r for r in self.rows if r.data_quality == CallDataQuality.DATA_MISSING]

    @property
    def ok_rows(self) -> list[CallRow]:
        """Return priced accounts safe both now and under stress."""
        return [
            r
            for r in self.rows
            if r.data_quality == CallDataQuality.OK
            and r.status_now == CallStatus.OK
            and r.status_stress == CallStatus.OK
        ]


class ExportArtifact(DeskModel):
    workspace_id: UUID
    id: UUID
    package_kind: ExportPackageKind
    batch_id: UUID | None = None
    policy_id: UUID
    call_snapshot_id: UUID
    schema_version: str = "desk-export/1"
    files: dict[str, bytes]
    manifest: dict[str, Any]
    created_at: datetime

    @field_validator("schema_version")
    @classmethod
    def _non_empty_schema(cls, v: str) -> str:
        return _non_empty_text(v, "schema_version")

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @model_validator(mode="after")
    def _package_kind_batch_match(self) -> ExportArtifact:
        if self.package_kind == ExportPackageKind.APPROVED_BATCH and self.batch_id is None:
            raise ValueError("approved_batch export artifacts require batch_id")
        if self.package_kind == ExportPackageKind.CALL_ONLY and self.batch_id is not None:
            raise ValueError("call_only export artifacts must not carry batch_id")
        return self


class ExportRegistration(DeskModel):
    workspace_id: UUID
    id: UUID
    artifact_id: UUID
    actor_id: UUID
    idempotency_key: UUID
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)


class ExportManifestFile(DeskModel):
    filename: str
    byte_count: int = Field(ge=0)
    sha256: str

    @field_validator("filename")
    @classmethod
    def _non_empty_filename(cls, v: str) -> str:
        return _non_empty_text(v, "filename")

    @field_validator("sha256")
    @classmethod
    def _valid_sha256(cls, v: str) -> str:
        if not isinstance(v, str) or not _SHA256_HEX_RE.fullmatch(v):
            raise ValueError("sha256 must be a 64-character lowercase hexadecimal digest")
        return v


class ExportReceipt(DeskModel):
    export_id: UUID
    artifact_id: UUID
    workspace_id: UUID
    package_kind: ExportPackageKind
    batch_id: UUID | None = None
    policy_id: UUID
    policy_version: int | None = Field(default=None, ge=1)
    call_snapshot_id: UUID
    as_of: date | None = None
    schema_version: str = EXPORT_SCHEMA_VERSION
    historical_policy: bool = False
    current_policy_id: UUID | None = None
    actor_id: UUID
    actor_role: AuditActorRole
    idempotency_key: UUID
    replayed: bool = False
    status_code: int = Field(default=201, ge=200, le=299)
    files: list[str]
    manifest: dict[str, Any]
    audit_event_ids: list[UUID] = Field(default_factory=list)
    created_at: datetime

    @field_validator("schema_version")
    @classmethod
    def _non_empty_schema(cls, v: str) -> str:
        return _non_empty_text(v, "schema_version")

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @model_validator(mode="after")
    def _package_kind_batch_match(self) -> ExportReceipt:
        if self.package_kind == ExportPackageKind.APPROVED_BATCH and self.batch_id is None:
            raise ValueError("approved_batch export receipt requires batch_id")
        if self.package_kind == ExportPackageKind.CALL_ONLY and self.batch_id is not None:
            raise ValueError("call_only export receipt must not carry batch_id")
        return self


class DeskJob(DeskModel):
    workspace_id: UUID
    id: UUID
    kind: str
    input_hash: str
    status: DeskJobStatus = DeskJobStatus.QUEUED
    attempts: int = Field(default=0, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime | None = None

    @field_validator("updated_at")
    @classmethod
    def _utc_updated(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)

    @field_validator("kind", "input_hash")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)


class AuditEvent(DeskModel):
    workspace_id: UUID
    event_id: UUID
    entity_type: str
    entity_id: UUID
    action: str
    actor_id: UUID
    actor_role: AuditActorRole
    before_state: dict[str, Any] | None = None
    after_state: dict[str, Any] | None = None
    reason: str | None = None
    request_id: UUID
    created_at: datetime

    @field_validator("entity_type", "action")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)

    @field_validator("created_at")
    @classmethod
    def _utc_created(cls, v: datetime) -> datetime:
        return ensure_utc(v)


class PageResult(DeskModel):
    items: list[dict[str, Any]]
    next_cursor: str | None = None
    limit: int = Field(ge=1, le=200)
    workspace_id: UUID


class DeskActor(DeskModel):
    user_id: UUID | None = None
    email: str | None = None
    role: Literal["maker", "checker", "visitor"]
    workspace_id: UUID
    authenticated: bool

    @model_validator(mode="after")
    def _privileged_role_requires_identity(self) -> DeskActor:
        if self.role in ("maker", "checker"):
            if not self.authenticated or self.user_id is None:
                raise ValueError("maker and checker actors must be authenticated with a user_id")
        return self


class TransitionCommand(DeskModel):
    kind: TransitionKind
    entity_id: UUID | None = None
    expected_revision: int | None = Field(default=None, ge=1)
    idempotency_key: UUID
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _entity_and_revision_requirements(self) -> TransitionCommand:
        if self.kind in {
            TransitionKind.DECIDE_PROPOSAL,
            TransitionKind.SUBMIT_BATCH,
            TransitionKind.REVIEW_BATCH,
            TransitionKind.EDIT_MEMO,
            TransitionKind.SUBMIT_MEMO,
            TransitionKind.REVIEW_MEMO,
        }:
            if self.entity_id is None:
                raise ValueError(f"{self.kind.value} requires entity_id")
            if self.expected_revision is None:
                raise ValueError(f"{self.kind.value} requires expected_revision")
        return self


class MemoSection(DeskModel):
    id: str
    title: str
    body: str

    @field_validator("id", "title", "body")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)


class MemoCitation(DeskModel):
    ref: int = Field(ge=1)
    chunk_id: str
    doc_id: str | None = None
    citation: str
    doc_title: str | None = None
    doc_number: str | None = None
    issuer: str | None = None
    url: str | None = None
    accessed: str | None = None
    status_note: str | None = None
    text: str | None = None
    score: float | None = None
    bm25_rank: int | None = None
    vector_rank: int | None = None

    @field_validator("chunk_id", "citation")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)

    @field_validator("score", mode="before")
    @classmethod
    def _finite_score(cls, v: Any) -> float | None:
        return validate_finite_float_or_none(v)


class MemoGuardMeta(DeskModel):
    source: str
    guard_passed: bool = True
    repaired: bool = False
    rejected_numbers: list[str] = Field(default_factory=list)
    citation_errors: list[str] = Field(default_factory=list)
    missing_sections: list[str] = Field(default_factory=list)
    mode_used: str = "bm25"

    @field_validator("source", "mode_used")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)


class Memo(DeskModel):
    workspace_id: UUID
    id: UUID
    as_of: date
    run_id: UUID
    policy_id: UUID
    revision: int = Field(ge=1)
    status: MemoStatus
    source_kind: MemoSourceKind
    title: str
    sections: list[MemoSection] = Field(default_factory=list)
    rendered_markdown: str
    citations: list[MemoCitation] = Field(default_factory=list)
    allowed_numbers: list[str] = Field(default_factory=list)
    guard_meta: MemoGuardMeta
    prompt_hash: str
    maker_id: UUID | None = None
    checker_id: UUID | None = None
    checker_reason: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    submitted_at: datetime | None = None
    reviewed_at: datetime | None = None

    @field_validator("title", "rendered_markdown", "prompt_hash")
    @classmethod
    def _non_empty(cls, v: str, info) -> str:
        return _non_empty_text(v, info.field_name)

    @field_validator("created_at", "updated_at", "submitted_at", "reviewed_at")
    @classmethod
    def _utc_optional(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)

    @model_validator(mode="after")
    def _no_self_check_and_reject_reason(self) -> Memo:
        if self.checker_id is not None and self.maker_id is not None and self.checker_id == self.maker_id:
            raise ValueError("checker_id must differ from maker_id (maker cannot check own memo)")
        if self.status == MemoStatus.REJECTED:
            if self.checker_reason is None or not self.checker_reason.strip():
                raise ValueError("Rejected memos require a non-whitespace checker_reason")
        return self


class MemoRevision(DeskModel):
    workspace_id: UUID
    id: UUID
    memo_id: UUID
    revision: int = Field(ge=1)
    editor_id: UUID
    editor_role: AuditActorRole
    source_kind: MemoSourceKind
    sections: list[MemoSection] = Field(default_factory=list)
    rendered_markdown: str
    citations: list[MemoCitation] = Field(default_factory=list)
    guard_meta: MemoGuardMeta
    edit_note: str | None = None
    created_at: datetime | None = None

    @field_validator("rendered_markdown")
    @classmethod
    def _non_empty_md(cls, v: str) -> str:
        return _non_empty_text(v, "rendered_markdown")

    @field_validator("created_at")
    @classmethod
    def _utc_optional(cls, v: datetime | None) -> datetime | None:
        return None if v is None else ensure_utc(v)


class TransitionResult(DeskModel):
    workspace_id: UUID
    kind: TransitionKind
    status_code: int = Field(ge=200, le=299)
    replayed: bool = False
    entity_type: str
    entity_id: UUID
    entity: dict[str, Any]
    policy_version: dict[str, Any] | None = None
    job_id: UUID | None = None
    audit_event_ids: list[UUID] = Field(default_factory=list)
    request_id: UUID


class CallPage(DeskModel):
    workspace_id: UUID
    status: Literal["ready", "recomputing"]
    as_of: date | None = None
    policy_id: UUID | None = None
    policy_version: int | None = None
    policy_source_kind: str | None = None
    snapshot_id: UUID | None = None
    book_id: UUID | None = None
    run_id: UUID | None = None
    data_mode: str | None = None
    ltv_basis: str = LtvBasis.APPROVED_COLLATERAL.value
    synthetic: bool = True
    items: list[dict[str, Any]] = Field(default_factory=list)
    next_cursor: str | None = None
    limit: int = Field(default=100, ge=1, le=200)
    total_rows: int = Field(default=0, ge=0)
    job_id: UUID | None = None
    job_status: str | None = None


class DemoLoginInfo(DeskModel):
    enabled: bool = False
    maker_email: str | None = None
    maker_password: str | None = None
    checker_email: str | None = None
    checker_password: str | None = None
    supabase_url: str | None = None
    supabase_anon_key: str | None = None
    reset_schedule: str = "Nightly at 00:17 ICT (17:17 UTC); retired demo workspaces retained 7 days"

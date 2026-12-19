"""Phase 4 Task 3: Grounded Vietnamese daily risk memo builder, LLM synthesizer, and deterministic fallback.

Invariants:
- Zero look-ahead: disclosures strictly filtered via ``events_known_at(..., as_of)``,
  official non-marginable lists strictly filtered via ``official_ineligibility_details_at(..., as_of)``,
  decisions strictly scoped to the target session and ICT business-date cutoff ``<= as_of``,
  and proposal snapshots bound to distinct trading sessions without mixed dates.
- Zero account PII in prompts or outputs: ``call_rows`` are strictly aggregated into counts,
  exchange breakdowns, and total shortfall (bn VND). Known identifiers (including short and
  numeric non-``ACC_`` IDs) are redacted from free-text fields before serialization without
  corrupting unrelated numeric metrics, and decoded LLM sections plus rendered Markdown are
  re-checked before acceptance.
- Strict grounding & citations: all 5 fixed Vietnamese sections are required, every standalone
  number must pass ``brief.llm_summary.verify_numeric_grounding`` (including directional sign),
  every ``[n]`` reference must resolve to ``1..len(citations)``, and every regulatory claim
  sentence plus ``regulatory_basis`` must include at least one valid ``[n]`` citation.
  A ``MemoDraft`` is returned ONLY after validation passes; otherwise a typed
  ``InsufficientRegulatoryEvidence`` result is returned.
- Free-tier / zero-API-key operation: degrades cleanly to BM25 retrieval + deterministic
  Vietnamese template whenever ``GEMINI_API_KEY`` is absent or the LLM draft fails validation
  after at most 1 repair attempt within a single memo-level monotonic time budget.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
import hashlib
import json
import math
import re
import time
from typing import Any, Callable
import unicodedata

import pandas as pd

from brief.llm_summary import (
    extract_numeric_tokens,
    gemini_generate,
    get_gemini_api_key,
    verify_numeric_grounding,
)
from ingestion.disclosures import events_known_at
from rag.agent import _numbers_from
from rag.index import load_index
from rag.retriever import Hit, HybridRetriever
from risk.desk.contracts import (
    CallRow,
    Decision,
    MemoCitation,
    MemoGuardMeta,
    MemoSection,
    MemoSourceKind,
    Proposal,
    ProposalDraft,
    today_vn,
)
from risk.desk.proposals import load_desk_workflow_config, official_ineligibility_details_at

# ---------------------------------------------------------------------------
# Fixed Vietnamese memo structure & config defaults
# ---------------------------------------------------------------------------
FIXED_MEMO_SECTIONS: tuple[tuple[str, str], ...] = (
    ("market_overview", "1. Bối cảnh & Biến động so với phiên trước"),
    ("proposals_and_decisions", "2. Đề xuất danh mục ký quỹ & Quyết định bàn rủi ro"),
    ("early_warning_calls", "3. Cảnh báo sớm tài khoản (Tổng hợp)"),
    ("disclosures_and_watch", "4. Sự kiện công bố thông tin & Lưu ý giám sát"),
    ("regulatory_basis", "5. Cơ sở pháp lý & Trích dẫn quy định"),
)
FIXED_MEMO_SECTION_IDS: tuple[str, ...] = tuple(sec_id for sec_id, _ in FIXED_MEMO_SECTIONS)
FIXED_MEMO_SECTION_TITLES: dict[str, str] = dict(FIXED_MEMO_SECTIONS)

DEFAULT_MEMO_CONFIG: dict[str, Any] = {
    "language": "vi",
    "max_proposals_in_prompt": 15,
    "max_disclosures_in_prompt": 15,
    "max_reg_passages": 6,
    "rag_mode": "hybrid",
    "llm_temperature": 0.1,
    "llm_max_output_tokens": 1800,
    "llm_timeout_seconds": 15.0,
    "llm_total_budget_seconds": 35.0,
    # The Gemini drafting path is experimental: free-text validation cannot yet prove every
    # paraphrase (see agent-fleet briefs/vn-p4-t3-followup.md). The deterministic template is the default.
    "llm_enabled": False,
    "fixed_section_ids": list(FIXED_MEMO_SECTION_IDS),
}

_ACTION_ORDER: dict[str, int] = {
    "remove": 0,
    "cut_ratio": 1,
    "restore": 2,
    "no_change": 3,
}

_ACTION_LABELS_VI: dict[str, str] = {
    "remove": "loại khỏi danh mục ký quỹ",
    "cut_ratio": "hạ tỷ lệ ký quỹ",
    "restore": "khôi phục ký quỹ",
    "no_change": "giữ nguyên tỷ lệ",
}

_EVENT_TYPE_LABELS_VI: dict[str, str] = {
    "suspension": "đình chỉ giao dịch",
    "restriction": "hạn chế giao dịch",
    "control": "diện kiểm soát",
    "warning": "diện cảnh báo",
    "audit_adverse": "ý kiến kiểm toán trái ngược",
    "audit_disclaimer": "từ chối đưa ra ý kiến kiểm toán",
    "audit_qualified": "ý kiến kiểm toán ngoại trừ",
    "late_filing": "chậm công bố thông tin",
    "loss_after_tax": "lợi nhuận sau thuế âm",
}

_VALID_EXCHANGES: frozenset[str] = frozenset({"HOSE", "HNX", "UPCOM"})
_EXCHANGE_ALIASES: dict[str, str] = {"HSX": "HOSE", "UPCOM": "UPCOM", "UPCoM": "UPCOM"}


def _norm_exchange(value: Any) -> str:
    """Exchange code restricted to the known venues; anything else (including a mis-mapped account
    identifier) becomes ``UNKNOWN`` so it can never reach the prompt as a "structured" field."""
    raw = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
    raw = _EXCHANGE_ALIASES.get(raw, raw)
    return raw if raw in _VALID_EXCHANGES else "UNKNOWN"


# Reason codes emitted by risk.desk.proposals._make_regulatory_reason for official non-marginable lists.
_REGULATORY_REASON_CODES: frozenset[str] = frozenset({"regulatory"})

_VALID_DATA_QUALITIES: frozenset[str] = frozenset({"OK", "DATA_MISSING"})
_VALID_CALL_STATUSES: frozenset[str] = frozenset({"OK", "MARGIN_CALL", "FORCE_SELL", "DATA_MISSING"})

_FORBIDDEN_PII_KEYS: frozenset[str] = frozenset(
    {"account_id", "account_ids", "client_id", "customer_id"}
)
_STRUCTURED_NON_FREETEXT_KEYS: frozenset[str] = frozenset(
    {"as_of", "event_date", "ticker", "exchange", "action", "status", "event_type", "data_status", "prompt_hash"}
)
_ACC_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])ACC_[A-Za-z0-9_\-]+", re.IGNORECASE)
_ACCOUNT_KEY_RE = re.compile(r"(?<![A-Za-z0-9])account_ids?(?![A-Za-z0-9])", re.IGNORECASE)
_ACCOUNT_CUE_PREFIX_RE = re.compile(
    r"(?i)(?:tài\s*khoản|tk|khách\s*hàng|mã\s*kh|mã\s*tk|account|acct|client|customer|user|id|#)\s*[:#\-]?\s*$",
    re.UNICODE,
)
_METRIC_PREFIX_RE = re.compile(
    r"(?i)(?:ngày|tháng|năm|quý|điều|khoản|quyết\s*định|thông\s*tư|luật|npat|lnst|publicdate|lỗ|lãi|doanh\s*thu|tỷ\s*lệ)\s*[=:+\-\u2212]?\s*$",
    re.UNICODE,
)
_METRIC_SUFFIX_RE = re.compile(
    r"(?i)^(?:[%BMKx](?![A-Za-z0-9])|/(?:qđ|tt|qh|nđ)|\s*(?:tỷ|triệu|nghìn|ngàn|đồng|vnd|ngày|tháng|năm|quý|cổ\s*phiếu|cp|phiên|lần|tài\s*khoản|đề\s*xuất|mã|sự\s*kiện|lượt|phê\s*duyệt|ghi\s*đè|gọi\s*ký\s*quỹ|giải\s*chấp|thiếu\s*dữ\s*liệu|điều|khoản)(?!\w))",
    re.UNICODE,
)
_CITATION_REF_RE = re.compile(r"\[(\d+)\]")
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)

# Legal / regulatory claim detector (NFC-normalized Vietnamese, avoiding false positives on
# "tài khoản", "điều chỉnh", and "quyết định bàn rủi ro / phê duyệt / ghi đè").
_REGULATORY_CLAIM_RE = re.compile(
    r"(?i)(?:"
    r"(?<!\w)điều(?:\s+\d+[a-zđ]?\b|\s+khoản\b|\s+này\b)"
    r"|(?<!tài\s)(?<!\w)khoản\s+\d+[a-zđ]?\b"
    r"|(?<!\w)thông\s+tư(?!\w)"
    r"|(?<!\w)quyết\s+định(?!\w)(?!\s+(?:bàn\s+rủi\s+ro|phê\s+duyệt|ghi\s+đè|nội\s+bộ))"
    r"|qđ[\-\s]*(?:ubck|sgdhcm|sgdhn)"
    r"|tt[\-\s]*btc"
    r"|(?<!\w)luật(?!\w)"
    r"|(?<!\w)nghị\s+định(?!\w)"
    r"|không\s+đủ\s+điều\s+kiện"
    r")",
    re.UNICODE,
)

MEMO_SYSTEM_PROMPT = (
    "Bạn là chuyên viên phân tích rủi ro ký quỹ tại một công ty chứng khoán Việt Nam (HOSE + HNX). "
    "Nhiệm vụ: soạn Bản tin rủi ro ký quỹ hàng ngày bằng tiếng Việt chuẩn mực, súc tích, chỉ dựa trên "
    "dữ liệu trong khối PROMPT_FACTS và các đoạn quy định trong khối CITATIONS.\n"
    "Quy tắc bắt buộc:\n"
    "1. Trả về DUY NHẤT một đối tượng JSON hợp lệ (không thêm chữ ngoài JSON) với đúng 5 khóa: "
    '"market_overview", "proposals_and_decisions", "early_warning_calls", '
    '"disclosures_and_watch", "regulatory_basis". Giá trị mỗi khóa là đoạn văn tiếng Việt thuần túy '
    "(có thể dùng gạch đầu dòng '- '), không rỗng.\n"
    "2. Kỷ luật số liệu tuyệt đối: MỌI con số xuất hiện trong văn bản phải trùng khớp với số có sẵn "
    "trong PROMPT_FACTS hoặc CITATIONS và đúng chiều tăng/giảm (không tự tính tổng/hiệu/tỷ lệ mới, "
    "không đảo dấu tăng/giảm, không bịa số phần trăm hoặc ngày tháng).\n"
    "3. Kỷ luật trích dẫn: MỌI câu nhắc tới quy định pháp lý (Điều, Khoản, Thông tư, Quyết định, "
    "QĐ-UBCK, TT-BTC, Luật, nghị định, không đủ điều kiện) và toàn bộ mục regulatory_basis phải gắn "
    "trích dẫn [n] hợp lệ từ khối CITATIONS. Không được tự tạo số trích dẫn không tồn tại.\n"
    "4. Không bao giờ đề cập hay suy đoán mã định danh tài khoản khách hàng cá nhân."
)


# ---------------------------------------------------------------------------
# Typed outputs
# ---------------------------------------------------------------------------
class AccountIdGuard:
    """Known account identifiers used only for redaction/leak checks.

    Iterable for the matchers, but never serialized: ``repr``/``str`` show only the count, pickling
    raises, and ``copy.deepcopy`` (used by ``dataclasses.asdict``) returns the same opaque object, so
    the plaintext identifiers cannot reach logs, JSON, caches or the LLM through the context object.
    """

    __slots__ = ("__ids",)

    def __init__(self, ids: Iterable[str] = ()) -> None:
        self.__ids = tuple(sorted({_norm_id(x) for x in ids if _norm_id(x)}))

    def __iter__(self):
        return iter(self.__ids)

    def __len__(self) -> int:
        return len(self.__ids)

    def __bool__(self) -> bool:
        return bool(self.__ids)

    def __repr__(self) -> str:
        return f"AccountIdGuard(<{len(self.__ids)} redacted>)"

    __str__ = __repr__

    def __copy__(self) -> "AccountIdGuard":
        return self

    def __deepcopy__(self, memo: dict) -> "AccountIdGuard":
        return self

    def __reduce__(self):
        raise TypeError("AccountIdGuard holds customer identifiers and cannot be serialized")

    def __getstate__(self):
        raise TypeError("AccountIdGuard holds customer identifiers and cannot be serialized")


@dataclass(frozen=True)
class MemoContext:
    as_of: date
    prompt_facts: dict[str, Any]
    citations: list[MemoCitation]
    mode_used: str
    prompt_hash: str
    memo_cfg: dict[str, Any] = field(default_factory=dict)
    retrieval_queries: list[str] = field(default_factory=list)
    known_account_ids: AccountIdGuard = field(default_factory=AccountIdGuard, repr=False)


@dataclass(frozen=True)
class MemoValidationResult:
    passed: bool
    checked_numbers: list[str]
    rejected_numbers: list[str]
    citation_errors: list[str]
    missing_sections: list[str]
    cited_refs: list[int]


@dataclass(frozen=True)
class MemoDraft:
    as_of: date
    title: str
    source_kind: MemoSourceKind
    sections: list[MemoSection]
    rendered_markdown: str
    citations: list[MemoCitation]
    allowed_numbers: list[str]
    guard_meta: MemoGuardMeta
    prompt_hash: str
    pre_fallback_guard_passed: bool | None = None


@dataclass(frozen=True)
class InsufficientRegulatoryEvidence:
    as_of: date
    reason: str
    message: str
    guard_meta: MemoGuardMeta
    prompt_hash: str
    citation_errors: list[str] = field(default_factory=list)
    rejected_numbers: list[str] = field(default_factory=list)
    missing_sections: list[str] = field(default_factory=list)
    pre_fallback_guard_passed: bool | None = None


MemoGenerationResult = MemoDraft | InsufficientRegulatoryEvidence


# ---------------------------------------------------------------------------
# Helpers: config, normalization, PII redaction/guard, formatting
# ---------------------------------------------------------------------------
def _to_date(value: date | datetime | pd.Timestamp | str) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _to_vn_business_date(value: Any) -> date | None:
    """Convert a date or timestamp to its ``Asia/Ho_Chi_Minh`` business date."""
    if value is None or value is pd.NaT:
        return None
    if isinstance(value, bool) or isinstance(value, (int, float)):
        raise ValueError(f"Invalid timestamp/date value: {value!r}")
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        if value.tzinfo is not None:
            return today_vn(value.to_pydatetime())
        return value.date()
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return today_vn(value)
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    if "T" in raw or "t" in raw or " " in raw or "+" in raw or raw.endswith(("Z", "z")):
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
        return today_vn(parsed) if parsed.tzinfo is not None else parsed.date()
    return date.fromisoformat(raw)


def _nfc(text: Any) -> str:
    return unicodedata.normalize("NFC", str(text or "")).strip()


def _norm_id(value: Any) -> str:
    """Canonical form for account identifiers AND the text scanned for them (NFKC, so canonically or
    compatibility-equivalent spellings - composed/decomposed accents, full-width digits - match)."""
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _to_float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


_TRUE_STRINGS = frozenset({"true", "t", "1", "yes", "y"})
_FALSE_STRINGS = frozenset({"false", "f", "0", "no", "n", ""})


def _parse_bool_flag(value: Any) -> bool | None:
    """Strict boolean parse for serialized flags; ``None`` means invalid/unknown (never truthiness)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value) if value in (0, 1) else None
    if isinstance(value, str):
        low = value.strip().lower()
        if low in _TRUE_STRINGS:
            return True
        if low in _FALSE_STRINGS:
            return False
    return None


def _to_nonneg_int_or_none(value: Any) -> int | None:
    num = _to_float_or_none(value)
    if num is None or num < 0:
        return None
    return int(round(num))


def _to_ratio_num(value: Any) -> int | float | None:
    """Preserve missing/non-finite ratios as ``None`` rather than coercing them to 0."""
    num = _to_float_or_none(value)
    if num is None:
        return None
    if abs(num - round(num)) < 1e-9:
        return int(round(num))
    return round(num, 2)


def _fmt_ratio(value: int | float | None) -> str:
    if value is None:
        return "chưa xác định"
    if isinstance(value, int) or abs(float(value) - round(float(value))) < 1e-9:
        return f"{int(round(float(value)))}%"
    return f"{float(value):.2f}%"


def _fmt_bn(value: float) -> str:
    """Billion-VND amount at the facts' precision (4 dp), trimmed to at least 2 dp.

    Facts keep 4 decimals; printing only 2 turned a 1 million VND shortfall into "0.00".
    """
    txt = f"{float(value):.4f}"
    while txt.endswith("0") and len(txt.split(".")[1]) > 2:
        txt = txt[:-1]
    return txt


def _fmt_delta_vi(delta: int | float, unit: str = "", *, decimals: int = 0) -> str:
    """Format a signed delta in Vietnamese consistent with ``verify_numeric_grounding``."""
    suffix = f" {unit}".rstrip() if unit else ""
    if abs(float(delta)) < 1e-9:
        zero_str = _fmt_bn(0.0) if decimals == 4 else (f"{0.0:.{decimals}f}" if decimals > 0 else "0")
        return f"không đổi ({zero_str}{suffix})"
    if float(delta) > 0:
        mag = _fmt_bn(float(delta)) if decimals == 4 else (f"{float(delta):.{decimals}f}" if decimals > 0 else str(int(round(float(delta)))))
        return f"tăng {mag}{suffix}"
    mag = _fmt_bn(abs(float(delta))) if decimals == 4 else (f"{abs(float(delta)):.{decimals}f}" if decimals > 0 else str(int(round(abs(float(delta))))))
    return f"giảm {mag}{suffix}"


_SMALL_VND = 100_000  # below this a change/amount is shown in VND (4 decimals of billion VND would hide it)


def _fmt_shortfall_delta(calls: Mapping[str, Any]) -> str:
    delta_vnd = calls.get("delta_shortfall_vnd")
    if delta_vnd is not None and 0 < abs(int(delta_vnd)) < _SMALL_VND:
        return _fmt_delta_vi(int(delta_vnd), "đồng")
    return _fmt_delta_vi(calls["delta_shortfall_bn_vnd"], "tỷ VND", decimals=4)


def _fmt_shortfall_total(calls: Mapping[str, Any]) -> str:
    total_vnd = calls.get("total_shortfall_vnd")
    if total_vnd is not None and 0 < int(total_vnd) < _SMALL_VND:
        return f"{int(total_vnd)} đồng"
    return f"{_fmt_bn(calls['total_shortfall_bn_vnd'])} tỷ VND"


def load_memo_config(desk_cfg: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    """Return ``(memo_cfg, disclosure_lookback_days)`` merged with defaults."""
    root_cfg: Mapping[str, Any]
    if desk_cfg is None:
        root_cfg = load_desk_workflow_config()
    else:
        root_cfg = desk_cfg

    raw_memo = root_cfg.get("memo") if isinstance(root_cfg.get("memo"), Mapping) else (
        root_cfg if "max_proposals_in_prompt" in root_cfg or "fixed_section_ids" in root_cfg else {}
    )
    merged = dict(DEFAULT_MEMO_CONFIG)
    if isinstance(raw_memo, Mapping):
        for k, v in raw_memo.items():
            if v is not None:
                merged[k] = v

    proposals_cfg = root_cfg.get("proposals") if isinstance(root_cfg.get("proposals"), Mapping) else {}
    lookback_days = int(proposals_cfg.get("disclosure_lookback_days", 90))
    return merged, lookback_days


def _is_numeric_id_occurrence(text: str, start: int, end: int) -> bool:
    """Return True when a standalone numeric token looks like an account ID rather than a metric/date."""
    prefix = text[max(0, start - 35):start]
    suffix = text[end:min(len(text), end + 35)]

    if _ACCOUNT_CUE_PREFIX_RE.search(prefix):
        return True
    if start >= 2 and text[start - 1] in ".-/" and text[start - 2].isdigit():
        return False
    if end + 1 < len(text) and text[end] in ".-/" and text[end + 1].isdigit():
        return False
    if _METRIC_PREFIX_RE.search(prefix) or _METRIC_SUFFIX_RE.search(suffix):
        return False
    return True


_NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])\d+(?![A-Za-z0-9])")
_DIGIT_RUN_RE = re.compile(r"(?<!\d)\d+(?!\d)")


class _IdMatcher:
    """One compiled matcher per identifier set.

    Matching each of thousands of identifiers with its own regex recompiled ~1.5M patterns per memo
    (~6 minutes for a 5,000-account book). Semantics are unchanged: non-numeric IDs (>= 2 chars)
    match case-insensitively between non-alphanumerics; numeric IDs match whole digit runs between
    non-alphanumerics and then go through the same occurrence/cue checks.
    """

    __slots__ = ("all", "numeric", "alpha_re")

    def __init__(self, ids: tuple[str, ...]) -> None:
        norm = {t for t in (_norm_id(x) for x in ids) if t}
        self.all = frozenset(norm)
        self.numeric = frozenset(t for t in norm if t.isdigit())
        alpha = sorted((t for t in norm if not t.isdigit() and len(t) >= 2), key=lambda t: (-len(t), t))
        self.alpha_re = (
            re.compile(r"(?i)(?<![A-Za-z0-9])(?:" + "|".join(re.escape(t) for t in alpha) + r")(?![A-Za-z0-9])")
            if alpha
            else None
        )

    def numeric_hits(self, text: str) -> list[re.Match[str]]:
        if not self.numeric:
            return []
        return [m for m in _NUM_TOKEN_RE.finditer(text) if m.group(0) in self.numeric]


@lru_cache(maxsize=32)
def _id_matcher_cached(ids: tuple[str, ...]) -> _IdMatcher:
    return _IdMatcher(ids)


def _id_matcher(ids: Iterable[str]) -> _IdMatcher:
    return _id_matcher_cached(ids if isinstance(ids, tuple) else tuple(ids))


def _redact_account_identifiers(text: str, known_ids: Iterable[str] = ()) -> str:
    """Redact ``account_id``/``ACC_`` and known customer IDs (short or numeric) from free text."""
    out = unicodedata.normalize("NFKC", str(text or ""))
    out = _ACCOUNT_KEY_RE.sub("[REDACTED]", _ACC_TOKEN_RE.sub("[REDACTED]", out))
    matcher = _id_matcher(known_ids)
    if matcher.alpha_re is not None:
        out = matcher.alpha_re.sub("[REDACTED]", out)
    for m in reversed(matcher.numeric_hits(out)):
        if _is_numeric_id_occurrence(out, m.start(), m.end()):
            out = out[:m.start()] + "[REDACTED]" + out[m.end():]
    return out


def _reject_unsupported_account_ids(known_ids: Iterable[str]) -> None:
    """Fail closed on identifiers the redaction/guard cannot match safely (1-char non-numeric IDs).

    A single letter (e.g. "A") cannot be redacted from prose without destroying tier labels and
    words, and skipping it would let it reach the prompt facts / LLM prompt, so the memo refuses
    to build instead of silently leaking it.
    """
    bad = sorted({t for t in (_norm_id(x) for x in known_ids) if t and not t.isdigit() and len(t) < 2})
    if bad:
        raise ValueError(
            f"Unsupported account identifier format ({len(bad)} id(s) shorter than 2 non-numeric characters); "
            "refusing to build the memo"
        )


def _scrub_diagnostics(items: Iterable[Any], known_ids: Iterable[str]) -> list[str]:
    """Drop diagnostic entries (e.g. rejected numbers) that contain or equal a known account identifier."""
    ids = tuple(known_ids)
    matcher = _id_matcher(ids)
    out: list[str] = []
    for item in items:
        text = unicodedata.normalize("NFKC", str(item))
        stripped = text.strip()
        if _norm_id(stripped) in matcher.all or _contains_account_pii(text, forbidden_ids=ids):
            continue
        if matcher.numeric and any(m.group(0) in matcher.numeric for m in _DIGIT_RUN_RE.finditer(text)):
            continue
        out.append(text)
    return out


def _strip_valid_citation_markers(text: str, citations: Sequence[Any]) -> str:
    """Remove trusted ``[n]`` markers that refer to real citations before the account-ID scan."""
    # Canonical markers only: "[01]" is not ref 1 and may be a zero-padded identifier.
    valid = {str(int(getattr(c, "ref", -1))) for c in citations}
    return _CITATION_REF_RE.sub(lambda m: " " if m.group(1) in valid else m.group(0), text)


def _contains_account_pii(
    text: str, *, forbidden_ids: Iterable[str] = (), numeric_requires_cue: bool = False
) -> bool:
    """Detect account identifiers in text.

    ``numeric_requires_cue`` is for trusted template prose (the deterministic memo), whose bare small
    integers are generated counts: a numeric ID then only counts as leaked when an account cue
    ("tài khoản", "khách hàng", "#", ...) precedes it. Free text from sources is redacted earlier,
    and LLM output is always checked strictly.
    """
    text = unicodedata.normalize("NFKC", str(text or ""))
    if _ACCOUNT_KEY_RE.search(text) or _ACC_TOKEN_RE.search(text):
        return True
    matcher = _id_matcher(forbidden_ids)
    if matcher.alpha_re is not None and matcher.alpha_re.search(text):
        return True
    for m in matcher.numeric_hits(text):
        if numeric_requires_cue:
            if _ACCOUNT_CUE_PREFIX_RE.search(text[max(0, m.start() - 35):m.start()]):
                return True
        elif _is_numeric_id_occurrence(text, m.start(), m.end()):
            return True
    return False


def _walk_assert_no_pii(
    obj: Any,
    *,
    forbidden_ids: Sequence[str],
    parent_key: str = "",
) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k).strip()
            key_lower = key_str.lower()
            if key_lower in _FORBIDDEN_PII_KEYS or _ACCOUNT_KEY_RE.search(key_str) or _ACC_TOKEN_RE.search(key_str):
                raise ValueError(f"Forbidden account PII key detected in memo payload: {k!r}")
            if _norm_id(key_str) in _id_matcher(forbidden_ids).all or _contains_account_pii(
                key_str, forbidden_ids=forbidden_ids
            ):
                raise ValueError("Forbidden customer account identifier used as a memo payload key")
            _walk_assert_no_pii(v, forbidden_ids=forbidden_ids, parent_key=key_lower)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _walk_assert_no_pii(item, forbidden_ids=forbidden_ids, parent_key=parent_key)
    elif isinstance(obj, str):
        if _ACCOUNT_KEY_RE.search(obj):
            raise ValueError("Forbidden 'account_id' token detected in memo prompt payload")
        m_acc = _ACC_TOKEN_RE.search(obj)
        if m_acc:
            raise ValueError(f"Forbidden account identifier token detected in memo prompt payload: {m_acc.group(0)!r}")
        if parent_key not in _STRUCTURED_NON_FREETEXT_KEYS:
            if _contains_account_pii(obj, forbidden_ids=forbidden_ids):
                raise ValueError("Forbidden customer account identifier leaked into memo prompt payload")
        else:
            # Structured fields are exempt from the prose heuristics (dates, tickers), never from an
            # exact identifier match or a non-numeric identifier token.
            norm = _norm_id(obj)
            matcher = _id_matcher(forbidden_ids)
            if norm in matcher.all or (matcher.alpha_re is not None and matcher.alpha_re.search(norm)):
                raise ValueError("Forbidden customer account identifier leaked into a structured memo field")


def _assert_no_account_pii(
    payload: Any,
    *,
    forbidden_ids: Iterable[str] = (),
) -> None:
    """Fail closed if any forbidden account key, ``ACC_`` token, or known account ID appears."""
    ids_tuple = tuple(sorted({_norm_id(x) for x in forbidden_ids if _norm_id(x)}))
    if isinstance(payload, str):
        if _ACCOUNT_KEY_RE.search(payload):
            raise ValueError("Forbidden 'account_id' token detected in memo prompt payload")
        m_acc = _ACC_TOKEN_RE.search(payload)
        if m_acc:
            raise ValueError(f"Forbidden account identifier token detected in memo prompt payload: {m_acc.group(0)!r}")
        if _contains_account_pii(payload, forbidden_ids=ids_tuple):
            raise ValueError("Forbidden customer account identifier leaked into memo prompt payload")
        return

    _walk_assert_no_pii(payload, forbidden_ids=ids_tuple)


def _row_to_dict(row: Any) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    if hasattr(row, "model_dump"):
        return dict(row.model_dump(mode="python"))
    raise TypeError(f"Unsupported row object type: {type(row).__name__}")


def _enum_str(value: Any) -> str:
    if hasattr(value, "value"):
        return str(value.value)
    return str(value or "")


# ---------------------------------------------------------------------------
# Aggregation helpers (proposals, decisions, calls, official lists, disclosures)
# ---------------------------------------------------------------------------
def _normalize_proposal_rows(
    proposals: Sequence[Mapping[str, Any] | Proposal | ProposalDraft],
    *,
    snapshot_label: str,
    expected_date: date | None = None,
    strict_before: date | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Normalize a single trading-session proposal snapshot; reject mixed or mismatched dates."""
    staged: list[tuple[str, int | None, str | None, dict[str, Any]]] = []
    seen_dates: set[date] = set()
    cutoff = expected_date or (strict_before - timedelta(days=1) if strict_before is not None else None)

    for raw in proposals:
        d = _row_to_dict(raw)
        status_raw = _enum_str(d.get("status")).strip().lower()
        sup_date = _to_vn_business_date(d.get("superseded_at")) if d.get("superseded_at") is not None else None
        if status_raw == "superseded" or sup_date is not None:
            # A revision is history only from the business date it was superseded: a row superseded
            # today was still the effective revision of yesterday's snapshot.
            if sup_date is None:
                if expected_date is None:
                    raise ValueError(
                        f"{snapshot_label} has a superseded row without superseded_at: effective revision "
                        "cannot be established"
                    )
                continue
            row_session = _to_date(d["as_of"]) if d.get("as_of") is not None else cutoff
            if row_session is None or sup_date <= row_session:
                continue
        if d.get("as_of") is None and (expected_date is not None or strict_before is not None):
            # An undated row cannot be placed in a trading session: never let it bypass the checks.
            raise ValueError(f"{snapshot_label} contains a row without an explicit as_of snapshot date")
        if d.get("as_of") is not None:
            row_date = _to_date(d["as_of"])
            seen_dates.add(row_date)
            if expected_date is not None and row_date != expected_date:
                if len(seen_dates) > 1:
                    raise ValueError(
                        f"{snapshot_label} contains mixed trading-session dates: "
                        f"{sorted(dt.isoformat() for dt in seen_dates)}"
                    )
                raise ValueError(
                    f"{snapshot_label} date {row_date.isoformat()} does not match target as_of "
                    f"{expected_date.isoformat()}"
                )
            if strict_before is not None and row_date >= strict_before:
                raise ValueError(
                    f"{snapshot_label} date {row_date.isoformat()} must be strictly before target as_of "
                    f"{strict_before.isoformat()}"
                )
        if len(seen_dates) > 1:
            raise ValueError(
                f"{snapshot_label} contains mixed trading-session dates: "
                f"{sorted(dt.isoformat() for dt in seen_dates)}"
            )

        ticker = _nfc(d.get("ticker")).upper()
        if not ticker:
            continue
        pid = str(d["id"]).strip() if d.get("id") is not None and str(d["id"]).strip() else None
        rev = _to_nonneg_int_or_none(d.get("revision"))

        exchange = _norm_exchange(d.get("exchange"))
        action = _enum_str(d.get("action")).strip().lower() or "no_change"
        status = _enum_str(d.get("status")).strip().lower() or "proposed"
        cur_ratio = _to_ratio_num(d.get("current_ratio_pct"))
        prop_ratio = _to_ratio_num(d.get("proposed_ratio_pct"))
        prob = _to_float_or_none(d.get("p_ineligible_next"))
        prob_rounded = round(prob, 4) if prob is not None else None

        reason_codes: list[str] = []
        raw_reasons = d.get("reasons") or []
        is_regulatory = False
        for r in raw_reasons:
            if isinstance(r, Mapping):
                code = _nfc(r.get("code") or r.get("kind") or r.get("reason_code"))
                detail = _nfc(r.get("detail") or r.get("reason_text") or r.get("message"))
                if code:
                    reason_codes.append(code)
                category = _nfc(r.get("category")).lower()
                # Exact codes only: substring matching classified e.g.
                # "missing_official_list_coverage" as an official prohibition.
                if code.lower() in _REGULATORY_REASON_CODES or category in _REGULATORY_REASON_CODES:
                    is_regulatory = True
            elif isinstance(r, str) and r.strip():
                txt = _nfc(r)
                reason_codes.append(txt[:80])
                if txt.lower() in _REGULATORY_REASON_CODES:
                    is_regulatory = True

        staged.append((ticker, rev, pid,
            {
                "ticker": ticker,
                "exchange": exchange,
                "action": action,
                "status": status,
                "current_ratio_pct": cur_ratio,
                "proposed_ratio_pct": prop_ratio,
                "p_ineligible_next": prob_rounded,
                "reason_codes": reason_codes[:3],
                "is_regulatory": is_regulatory,
            }
        ))

    # One effective row per ticker: the highest revision. Two active rows that cannot be ordered
    # (same or missing revision) contradict each other and fail closed.
    by_ticker: dict[str, list[tuple[int | None, str | None, dict[str, Any]]]] = {}
    for ticker, rev, pid, row in staged:
        by_ticker.setdefault(ticker, []).append((rev, pid, row))
    normalized: list[dict[str, Any]] = []
    proposal_ids: dict[str, int | None] = {}
    for ticker, cands in by_ticker.items():
        if len(cands) > 1:
            revs = [c[0] for c in cands]
            if any(r is None for r in revs) or len(set(revs)) != len(revs):
                raise ValueError(
                    f"{snapshot_label} has {len(cands)} active rows for {ticker} without distinct revisions"
                )
            cands = [max(cands, key=lambda c: c[0])]
        rev, pid, row = cands[0]
        normalized.append(row)
        if pid:
            proposal_ids[pid] = rev
    return normalized, proposal_ids


def _previous_weekday(day: date) -> date:
    """Previous Mon-Fri date. Callers with an exchange calendar pass ``prev_session_date`` instead;
    around holidays this conservative default makes the comparison unavailable rather than wrong."""
    prev = day - timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= timedelta(days=1)
    return prev


def _summarize_proposals_and_decisions(
    proposals: Sequence[Mapping[str, Any] | Proposal | ProposalDraft],
    decisions: Sequence[Mapping[str, Any] | Decision] | None,
    prev_proposals: Sequence[Mapping[str, Any] | Proposal | ProposalDraft] | None,
    as_of: date,
    max_proposals: int,
    prev_session_date: date | None = None,
) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    cur_rows, cur_proposal_ids = _normalize_proposal_rows(
        proposals,
        snapshot_label="proposals",
        expected_date=as_of,
    )

    counts = {"remove": 0, "cut_ratio": 0, "restore": 0, "no_change": 0}
    by_exchange: dict[str, dict[str, int]] = {}
    regulatory_remove_count = 0
    missing_ratio_count = 0
    trigger_codes: set[str] = set()

    invalid_action_count = 0
    for row in cur_rows:
        # Normalize the action once; counts and the actionable list must use the same value.
        act = row["action"] if row["action"] in counts else "no_change"
        if row["action"] not in counts:
            invalid_action_count += 1
        row["action_normalized"] = act
        counts[act] += 1
        if act == "remove" and row["is_regulatory"]:
            regulatory_remove_count += 1
        if row["current_ratio_pct"] is None or row["proposed_ratio_pct"] is None:
            missing_ratio_count += 1
        ex = row["exchange"]
        ex_bucket = by_exchange.setdefault(
            ex, {"total": 0, "remove": 0, "cut_ratio": 0, "restore": 0, "no_change": 0}
        )
        ex_bucket["total"] += 1
        ex_bucket[act] += 1
        for rc in row["reason_codes"]:
            trigger_codes.add(rc.lower())

    def _ratio_drop(row: Mapping[str, Any]) -> float:
        cur_r = row["current_ratio_pct"]
        prop_r = row["proposed_ratio_pct"]
        if cur_r is None or prop_r is None:
            return -1.0
        return float(cur_r) - float(prop_r)

    actionable_rows = [r for r in cur_rows if r["action_normalized"] != "no_change"]
    actionable_rows.sort(
        key=lambda r: (
            _ACTION_ORDER.get(r["action"], 9),
            -(r["p_ineligible_next"] if r["p_ineligible_next"] is not None else -1.0),
            -_ratio_drop(r),
            r["ticker"],
        )
    )
    top_actionable = [
        {
            "ticker": r["ticker"],
            "exchange": r["exchange"],
            "action": r["action"],
            "current_ratio_pct": r["current_ratio_pct"],
            "proposed_ratio_pct": r["proposed_ratio_pct"],
            "p_ineligible_next": r["p_ineligible_next"],
            "is_regulatory": r["is_regulatory"],
        }
        for r in actionable_rows[:max_proposals]
    ]

    # Deltas vs the previous trading-session snapshot. The comparison is reported only when the
    # snapshot is explicitly dated AND is the expected previous session; otherwise it is unavailable.
    prev_rows: list[dict[str, Any]] | None = None
    prev_unavailable_reason: str | None = None
    if prev_proposals is not None:
        expected_prev = prev_session_date or _previous_weekday(as_of)
        try:
            prev_rows, _ = _normalize_proposal_rows(
                prev_proposals,
                snapshot_label="prev_proposals",
                strict_before=as_of,
            )
            prev_dates = {_to_date(_row_to_dict(r)["as_of"]) for r in prev_proposals}
            if prev_rows and prev_dates != {expected_prev}:
                prev_unavailable_reason = (
                    f"previous snapshot dated {sorted(d.isoformat() for d in prev_dates)} is not the expected "
                    f"previous trading session {expected_prev.isoformat()}"
                )
                prev_rows = None
        except ValueError as exc:
            # Corrupt snapshots (current-day rows, mixed dates) still fail closed; only a snapshot whose
            # session or effective revision cannot be established makes the comparison unavailable.
            if "without an explicit as_of" not in str(exc) and "effective revision cannot be established" not in str(exc):
                raise
            prev_unavailable_reason = str(exc)
            prev_rows = None
    has_prev = prev_rows is not None
    if prev_rows is not None:
        prev_counts = {"remove": 0, "cut_ratio": 0, "restore": 0, "no_change": 0}
        prev_by_action: dict[str, set[str]] = {"remove": set(), "cut_ratio": set(), "restore": set()}
        for r in prev_rows:
            act = r["action"] if r["action"] in prev_counts else "no_change"
            prev_counts[act] += 1
            if act in prev_by_action:
                prev_by_action[act].add(r["ticker"])
        cur_by_action: dict[str, set[str]] = {"remove": set(), "cut_ratio": set(), "restore": set()}
        for r in cur_rows:
            if r["action"] in cur_by_action:
                cur_by_action[r["action"]].add(r["ticker"])

        prev_actionable = prev_counts["remove"] + prev_counts["cut_ratio"] + prev_counts["restore"]
        cur_actionable = counts["remove"] + counts["cut_ratio"] + counts["restore"]
        delta_remove = counts["remove"] - prev_counts["remove"]
        delta_cut = counts["cut_ratio"] - prev_counts["cut_ratio"]
        delta_restore = counts["restore"] - prev_counts["restore"]
        delta_actionable = cur_actionable - prev_actionable
        new_remove_tickers = sorted(cur_by_action["remove"] - prev_by_action["remove"])[:max_proposals]
        new_cut_tickers = sorted(cur_by_action["cut_ratio"] - prev_by_action["cut_ratio"])[:max_proposals]
        new_restore_tickers = sorted(cur_by_action["restore"] - prev_by_action["restore"])[:max_proposals]
    else:
        delta_remove = None
        delta_cut = None
        delta_restore = None
        delta_actionable = None
        new_remove_tickers = []
        new_cut_tickers = []
        new_restore_tickers = []

    proposals_summary = {
        "total_proposals": len(cur_rows),
        "actionable_count": counts["remove"] + counts["cut_ratio"] + counts["restore"],
        "invalid_action_count": invalid_action_count,
        "remove_count": counts["remove"],
        "regulatory_remove_count": regulatory_remove_count,
        "cut_ratio_count": counts["cut_ratio"],
        "restore_count": counts["restore"],
        "no_change_count": counts["no_change"],
        "missing_ratio_count": missing_ratio_count,
        "by_exchange": {k: by_exchange[k] for k in sorted(by_exchange)},
        "has_previous_session": has_prev,
        "previous_session_unavailable_reason": prev_unavailable_reason,
        "delta_actionable_count": delta_actionable,
        "delta_remove_count": delta_remove,
        "delta_cut_ratio_count": delta_cut,
        "delta_restore_count": delta_restore,
        "new_remove_tickers": new_remove_tickers,
        "new_cut_tickers": new_cut_tickers,
        "new_restore_tickers": new_restore_tickers,
        "top_actionable": top_actionable,
    }

    approve_count = 0
    override_count = 0
    unattributed_decisions = 0
    for raw_dec in decisions or ():
        dec = _row_to_dict(raw_dec)

        # Enforce explicit session as_of if supplied on the decision.
        if dec.get("as_of") is not None:
            if _to_date(dec["as_of"]) != as_of:
                continue

        # Enforce point-in-time ICT cutoff on decision timestamps.
        raw_ts = dec.get("created_at") if dec.get("created_at") is not None else dec.get("decided_at")
        dec_date = _to_vn_business_date(raw_ts) if raw_ts is not None else None
        if dec_date is not None and dec_date > as_of:
            continue

        # Positive session attribution is required (never "counted unless proven otherwise"):
        #  - linked decisions count only when they point at a proposal of the current session
        #    (with an empty current proposal set, no linked decision can belong to it);
        #  - unlinked decisions count only when explicitly dated to the target session
        #    (session as_of or a decision timestamp on that business date).
        raw_pid = dec.get("proposal_id")
        linked = raw_pid is not None and str(raw_pid).strip() != ""
        if linked:
            pid = str(raw_pid).strip()
            if pid not in cur_proposal_ids:
                continue
            # A carried-over proposal keeps its id across sessions: the decision must also be
            # recorded during the target session and against the effective revision.
            dec_rev = _to_nonneg_int_or_none(dec.get("proposal_revision"))
            cur_rev = cur_proposal_ids[pid]
            if dec_rev is not None and cur_rev is not None and dec_rev != cur_rev:
                continue
        session_attributed = (dec.get("as_of") is not None and _to_date(dec["as_of"]) == as_of) or (
            dec_date is not None and dec_date == as_of
        )
        if not session_attributed:
            unattributed_decisions += 1
            continue

        act = _enum_str(dec.get("action")).strip().lower()
        if act == "approve":
            approve_count += 1
        elif act == "override":
            override_count += 1

    if decisions is None:
        # The caller could not read the session's decisions: report that, never "0 decisions".
        decisions_summary: dict[str, Any] = {"available": False, "data_status": "unavailable"}
        return proposals_summary, decisions_summary, trigger_codes
    decisions_summary = {
        "available": True,
        "total_decisions": approve_count + override_count,
        "approve_count": approve_count,
        "override_count": override_count,
        # Decisions that could not be attributed to the target session are reported, not counted.
        "unattributed_decision_count": unattributed_decisions,
    }
    return proposals_summary, decisions_summary, trigger_codes


def _aggregate_call_rows(
    rows: Sequence[Mapping[str, Any] | CallRow],
) -> tuple[dict[str, Any], set[str]]:
    """Aggregate early-warning call rows without retaining any ``account_id``.

    Incomplete or invalid rows (missing valuation statuses, missing data_quality, or
    missing/non-finite shortfall on a supposedly priced row) are classified as
    ``DATA_MISSING`` rather than healthy ``OK``.
    """
    raw_account_ids: set[str] = set()
    total_accounts = 0
    ok_count = 0
    margin_call_count = 0
    force_sell_count = 0
    data_missing_count = 0
    newly_crossing_count = 0
    zero_capacity_count = 0
    total_shortfall_vnd = 0
    by_exchange: dict[str, dict[str, Any]] = {}

    unpriced_ids: set[str] = set()
    unpriced_without_id = 0
    for raw in rows:
        d = _row_to_dict(raw)
        raw_id = ""
        if d.get("account_id") is not None:
            raw_id = _norm_id(d["account_id"])
            if raw_id:
                raw_account_ids.add(raw_id)
        total_accounts += 1

        raw_dq = d.get("data_quality")
        raw_st_now = d.get("status_now")
        raw_st_stress = d.get("status_stress")
        dq = _enum_str(raw_dq).strip().upper() if raw_dq is not None else ""
        st_now = _enum_str(raw_st_now).strip().upper() if raw_st_now is not None else ""
        st_stress = _enum_str(raw_st_stress).strip().upper() if raw_st_stress is not None else ""
        shortfall_val = _to_nonneg_int_or_none(d.get("shortfall_vnd"))

        has_valid_fields = (
            dq in _VALID_DATA_QUALITIES
            and st_now in _VALID_CALL_STATUSES
            and st_stress in _VALID_CALL_STATUSES
        )
        is_explicit_missing = dq == "DATA_MISSING" or st_now == "DATA_MISSING" or st_stress == "DATA_MISSING"
        newly_flag = _parse_bool_flag(d.get("newly_crossing"))
        zero_flag = _parse_bool_flag(d.get("zero_capacity"))
        # An unparseable flag makes the row's risk classification untrustworthy -> count it as missing.
        invalid_flags = newly_flag is None or zero_flag is None
        is_missing = (not has_valid_fields) or is_explicit_missing or (shortfall_val is None) or invalid_flags

        is_force = (not is_missing) and (st_now == "FORCE_SELL" or st_stress == "FORCE_SELL")
        is_call = (not is_missing) and (not is_force) and (st_now == "MARGIN_CALL" or st_stress == "MARGIN_CALL")

        shortfall = 0 if is_missing else (shortfall_val or 0)
        if is_missing:
            data_missing_count += 1
            if raw_id:
                unpriced_ids.add(raw_id)
            else:
                unpriced_without_id += 1
        elif is_force:
            force_sell_count += 1
        elif is_call:
            margin_call_count += 1
        else:
            ok_count += 1

        if not is_missing and newly_flag:
            newly_crossing_count += 1
        if zero_flag:
            zero_capacity_count += 1
        total_shortfall_vnd += shortfall

        ex_raw = d.get("exchange") or d.get("primary_exchange")
        if ex_raw:
            ex = _norm_exchange(ex_raw)
            bucket = by_exchange.setdefault(
                ex,
                {
                    "total_accounts": 0,
                    "margin_call_count": 0,
                    "force_sell_count": 0,
                    "shortfall_vnd": 0,
                },
            )
            bucket["total_accounts"] += 1
            if is_force:
                bucket["force_sell_count"] += 1
            elif is_call:
                bucket["margin_call_count"] += 1
            bucket["shortfall_vnd"] += shortfall

    ex_summary = {
        ex: {
            "total_accounts": b["total_accounts"],
            "margin_call_count": b["margin_call_count"],
            "force_sell_count": b["force_sell_count"],
            "shortfall_bn_vnd": round(b["shortfall_vnd"] / 1_000_000_000, 4),
        }
        for ex, b in sorted(by_exchange.items())
    }

    summary = {
        "total_accounts": total_accounts,
        "ok_count": ok_count,
        "margin_call_count": margin_call_count,
        "force_sell_count": force_sell_count,
        "warning_count": margin_call_count + force_sell_count,
        "data_missing_count": data_missing_count,
        "newly_crossing_count": newly_crossing_count,
        "zero_capacity_count": zero_capacity_count,
        "total_shortfall_bn_vnd": round(total_shortfall_vnd / 1_000_000_000, 4),
        # Exact integer total: small amounts (< 50,000 VND) vanish at 4 decimals of billion VND.
        "total_shortfall_vnd": int(total_shortfall_vnd),
        # total_shortfall_bn_vnd covers priced accounts only; unpriced ones are counted in data_missing_count.
        "shortfall_scope": "priced_accounts_only" if data_missing_count else "all_accounts",
        "by_exchange": ex_summary,
        "_unpriced_key": (frozenset(unpriced_ids), unpriced_without_id),
    }
    return summary, raw_account_ids


def _call_snapshot_date(
    rows: Sequence[Mapping[str, Any] | CallRow], explicit: date | None, label: str
) -> date | None:
    """Session date of a call snapshot from the caller's explicit date and/or per-row ``as_of``.

    ``CallRow`` carries no date, so callers pass the snapshot date; mapping rows may carry ``as_of``.
    Conflicting dates raise; ``None`` means the session cannot be established.
    """
    dates: set[date] = set()
    if explicit is not None:
        dates.add(_to_date(explicit))
    undated_rows = 0
    for raw in rows:
        row_dates = set()
        if isinstance(raw, Mapping):
            for key in ("as_of", "session_date"):
                if raw.get(key) is not None:
                    row_dates.add(_to_date(raw[key]))
        if not row_dates:
            undated_rows += 1
        dates |= row_dates
    if len(dates) > 1:
        raise ValueError(f"{label} contains mixed session dates: {sorted(d.isoformat() for d in dates)}")
    if explicit is None and dates and undated_rows:
        # One dated row must not vouch for the others.
        raise ValueError(f"{label} mixes dated and undated rows ({undated_rows} undated) without a snapshot date")
    return next(iter(dates), None)


def _summarize_early_warning(
    call_rows: Sequence[Mapping[str, Any] | CallRow],
    prev_call_rows: Sequence[Mapping[str, Any] | CallRow] | None,
    *,
    as_of: date | None = None,
    call_rows_as_of: date | None = None,
    prev_call_rows_as_of: date | None = None,
    prev_session_date: date | None = None,
) -> tuple[dict[str, Any], set[str]]:
    cur, raw_ids = _aggregate_call_rows(call_rows)
    prev_unavailable_reason: str | None = None
    if as_of is not None:
        # Today's totals must come from today's snapshot: an undated or differently dated snapshot
        # (future rows, a stale run) fails closed instead of being reported as the target session.
        cur_date = _call_snapshot_date(call_rows, call_rows_as_of, "call_rows")
        if call_rows and cur_date is None:
            raise ValueError("call_rows session date is unknown; pass call_rows_as_of for the target session")
        if cur_date is not None and cur_date != as_of:
            raise ValueError(
                f"call_rows session {cur_date.isoformat()} does not match target as_of {as_of.isoformat()}"
            )
        if prev_call_rows is not None:
            expected_prev = prev_session_date or _previous_weekday(as_of)
            prev_date = _call_snapshot_date(prev_call_rows, prev_call_rows_as_of, "prev_call_rows")
            if prev_date is not None and prev_date >= as_of:
                raise ValueError(
                    f"prev_call_rows session {prev_date.isoformat()} must be strictly before target as_of "
                    f"{as_of.isoformat()}"
                )
            if prev_date != expected_prev:
                # Still aggregated below for identifier redaction, but never compared.
                prev_unavailable_reason = (
                    "previous call snapshot session is unknown"
                    if prev_date is None
                    else f"previous call snapshot dated {prev_date.isoformat()} is not the expected previous "
                    f"trading session {expected_prev.isoformat()}"
                )
    if prev_call_rows is not None:
        prev, prev_ids = _aggregate_call_rows(prev_call_rows)
        raw_ids |= prev_ids
    if prev_call_rows is not None and prev_unavailable_reason is None:
        cur["previous_session_unavailable_reason"] = None
        cur["has_previous_session"] = True
        cur["delta_margin_call_count"] = cur["margin_call_count"] - prev["margin_call_count"]
        cur["delta_force_sell_count"] = cur["force_sell_count"] - prev["force_sell_count"]
        cur["delta_warning_count"] = cur["warning_count"] - prev["warning_count"]
        cur["delta_data_missing_count"] = cur["data_missing_count"] - prev["data_missing_count"]
        # Unpriced accounts contribute 0 to the priced subtotal, so a portfolio delta is only meaningful
        # when valuation coverage is complete on both sessions; otherwise withhold it.
        # Comparable only when the same accounts are unpriced on both sessions (rows without an id
        # cannot be matched, so any of them makes coverage unverifiable).
        cur_key, prev_key = cur["_unpriced_key"], prev["_unpriced_key"]
        comparable = cur_key[1] == 0 and prev_key[1] == 0 and cur_key[0] == prev_key[0]
        cur["shortfall_delta_comparable"] = comparable
        # Subtract exact integer VND totals, then convert (never subtract rounded billions).
        delta_vnd = cur["total_shortfall_vnd"] - prev["total_shortfall_vnd"] if comparable else None
        cur["delta_shortfall_vnd"] = delta_vnd
        cur["delta_shortfall_bn_vnd"] = round(delta_vnd / 1_000_000_000, 4) if delta_vnd is not None else None
    else:
        cur["has_previous_session"] = False
        cur["previous_session_unavailable_reason"] = prev_unavailable_reason
        cur["delta_margin_call_count"] = None
        cur["delta_force_sell_count"] = None
        cur["delta_warning_count"] = None
        cur["delta_data_missing_count"] = None
        cur["delta_shortfall_bn_vnd"] = None
        cur["delta_shortfall_vnd"] = None
        cur["shortfall_delta_comparable"] = False
    cur.pop("_unpriced_key", None)
    return cur, raw_ids


def _summarize_official_lists(
    official_lists: pd.DataFrame | None,
    as_of: date,
    max_items: int,
) -> tuple[dict[str, Any], set[str]]:
    """Summarize causal official non-marginable lists strictly from effective membership at ``as_of``."""
    trigger_reasons: set[str] = set()
    if official_lists is not None:
        # Duplicate index labels (concatenated frames) make label-based reselection in
        # official_ineligibility_details_at expand rows and misalign; use a fresh positional index.
        official_lists = official_lists.reset_index(drop=True)
    if official_lists is None:
        return {
            "available": False,
            "data_status": "unavailable",
            "official_ineligible_count": None,
            "by_exchange": {},
            "delta_official_ineligible_count": None,
            "newly_added_tickers": [],
            "newly_removed_tickers": [],
            "reason_code_counts": {},
        }, trigger_reasons

    if official_lists.empty:
        return {
            "available": True,
            "data_status": "available",
            "official_ineligible_count": 0,
            "by_exchange": {},
            "delta_official_ineligible_count": 0,
            "newly_added_tickers": [],
            "newly_removed_tickers": [],
            "reason_code_counts": {},
        }, trigger_reasons

    # Strict point-in-time effective membership at as_of and as_of - 1 day.
    cur_details = official_ineligibility_details_at(official_lists, as_of)
    prev_details = official_ineligibility_details_at(official_lists, as_of - timedelta(days=1))

    cur_tickers = {tk for _, tk in cur_details}
    prev_tickers = {tk for _, tk in prev_details}

    by_exchange: dict[str, int] = {}
    for ex, _ in cur_details:
        ex_key = _norm_exchange(ex)
        by_exchange[ex_key] = by_exchange.get(ex_key, 0) + 1

    # Active reason counts come strictly from effective membership (never removed/expired rows).
    reason_counts: dict[str, int] = {}
    as_of_iso = as_of.isoformat()
    for key, info in cur_details.items():
        raw_rc = str(info.get("reason_code") or "")
        parts = [p.strip().lower() for p in raw_rc.split("|") if p.strip()]
        for code in parts:
            reason_counts[code] = reason_counts.get(code, 0) + 1

        # Daily retrieval triggers derive strictly from today's additions or reason changes.
        prev_info = prev_details.get(key)
        is_daily_change = (
            prev_info is None
            or info.get("announce_date") == as_of_iso
            or str(prev_info.get("reason_code") or "") != raw_rc
        )
        if is_daily_change:
            for code in parts:
                trigger_reasons.add(code)

    newly_added = sorted(cur_tickers - prev_tickers)[:max_items]
    newly_removed = sorted(prev_tickers - cur_tickers)[:max_items]
    return {
        "available": True,
        "data_status": "available",
        "official_ineligible_count": len(cur_tickers),
        "by_exchange": {k: by_exchange[k] for k in sorted(by_exchange)},
        "delta_official_ineligible_count": len(cur_tickers) - len(prev_tickers),
        "newly_added_tickers": newly_added,
        "newly_removed_tickers": newly_removed,
        "reason_code_counts": {k: reason_counts[k] for k in sorted(reason_counts)},
    }, trigger_reasons


def _summarize_disclosures(
    disclosures: pd.DataFrame | None,
    as_of: date,
    lookback_days: int,
    max_disclosures: int,
    *,
    known_account_ids: Iterable[str] = (),
) -> tuple[dict[str, Any], set[str]]:
    """Summarize causal corporate disclosures strictly via ``events_known_at``."""
    trigger_types: set[str] = set()
    if disclosures is None:
        return {
            "available": False,
            "data_status": "unavailable",
            "lookback_days": lookback_days,
            "total_disclosures_in_window": None,
            "today_disclosures_count": None,
            "by_event_type": {},
            "recent": [],
        }, trigger_types

    if disclosures.empty:
        return {
            "available": True,
            "data_status": "available",
            "lookback_days": lookback_days,
            "total_disclosures_in_window": 0,
            "today_disclosures_count": 0,
            "by_event_type": {},
            "recent": [],
        }, trigger_types

    # Duplicate index labels (e.g. concatenated frames) make label-based selection in events_known_at
    # also return future rows that share a label, so select on a fresh positional index and re-check.
    known = events_known_at(disclosures.reset_index(drop=True), as_of, lookback_days=lookback_days)
    if not known.empty:
        _ev = pd.to_datetime(known["event_date"], errors="coerce").dt.date
        _start = as_of - timedelta(days=int(lookback_days))
        known = known.loc[_ev.notna() & (_ev <= as_of) & (_ev >= _start)].reset_index(drop=True)
    if known.empty:
        return {
            "available": True,
            "data_status": "available",
            "lookback_days": lookback_days,
            "total_disclosures_in_window": 0,
            "today_disclosures_count": 0,
            "by_event_type": {},
            "recent": [],
        }, trigger_types

    known = known.copy()
    known["_event_date"] = pd.to_datetime(known["event_date"], errors="coerce").dt.date
    known["_ticker"] = known["ticker"].fillna("").astype(str).str.strip().str.upper()
    known["_exchange"] = (
        known["exchange"].map(_norm_exchange) if "exchange" in known.columns else "UNKNOWN"
    )
    known["_event_type"] = known["event_type"].fillna("").astype(str).str.strip().str.lower()
    known = known.sort_values(
        ["_event_date", "_ticker", "_event_type"],
        ascending=[False, True, True],
        kind="mergesort",
    )

    by_event_type: dict[str, int] = {}
    for et in known["_event_type"]:
        if et:
            by_event_type[et] = by_event_type.get(et, 0) + 1
            trigger_types.add(et)

    today_count = int((known["_event_date"] == as_of).sum())
    recent: list[dict[str, str]] = []
    for _, row in known.head(max_disclosures).iterrows():
        raw_detail = _nfc(row.get("detail", ""))
        redacted_detail = _redact_account_identifiers(raw_detail, known_account_ids)
        if len(redacted_detail) > 160:
            redacted_detail = redacted_detail[:157].rstrip() + "..."
        recent.append(
            {
                "event_date": row["_event_date"].isoformat(),
                "ticker": str(row["_ticker"]),
                "exchange": str(row["_exchange"]),
                "event_type": str(row["_event_type"]),
                "detail": redacted_detail,
            }
        )

    return {
        "available": True,
        "data_status": "available",
        "lookback_days": lookback_days,
        "total_disclosures_in_window": int(len(known)),
        "today_disclosures_count": today_count,
        "by_event_type": {k: by_event_type[k] for k in sorted(by_event_type)},
        "recent": recent,
    }, trigger_types


# ---------------------------------------------------------------------------
# Trigger-aware RAG retrieval (interleaved so active triggers are never starved)
# ---------------------------------------------------------------------------
def _build_regulation_queries(
    proposals_summary: Mapping[str, Any],
    calls_summary: Mapping[str, Any],
    official_summary: Mapping[str, Any],
    disclosures_summary: Mapping[str, Any],
    triggers: set[str],
) -> list[str]:
    queries: list[str] = [
        "chứng khoán không đủ điều kiện giao dịch ký quỹ Điều 3 87/QĐ-UBCK",
        "tỷ lệ ký quỹ ban đầu tỷ lệ ký quỹ duy trì lệnh gọi ký quỹ xử lý tài sản bảo đảm 87/QĐ-UBCK",
    ]
    if "tax_violation" in triggers:
        queries.append("vi phạm pháp luật về thuế 1205/QĐ-UBCK khoản 5 Điều 3 87/QĐ-UBCK")
    if (
        (disclosures_summary.get("total_disclosures_in_window") or 0) > 0
        or triggers & {"late_filing", "warning", "control", "suspension", "audit_qualified", "audit_adverse", "audit_disclaimer"}
    ):
        queries.append(
            "chậm công bố thông tin báo cáo tài chính kiểm toán cảnh báo kiểm soát 96/2020/TT-BTC 120/2020/TT-BTC"
        )
    if (
        (proposals_summary.get("actionable_count") or 0) > 0
        or (official_summary.get("official_ineligible_count") or 0) > 0
        or (calls_summary.get("warning_count") or 0) > 0
    ):
        queries.append("giao dịch ký quỹ tỷ lệ ký quỹ công ty chứng khoán 120/2020/TT-BTC 121/2020/TT-BTC")
    return queries


def _latest_possible_date(raw: Any) -> date | None:
    """Latest date a possibly partial ISO date ("2025", "2025-05", "2025-05-12") can denote.

    Partial dates resolve to the END of their period so a document is never treated as known before
    it can have existed. Missing/unparseable values return ``None`` (callers fail closed).
    """
    txt = str(raw or "").strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt):
            return date.fromisoformat(txt)
        if re.fullmatch(r"\d{4}-\d{2}", txt):
            y, m = int(txt[:4]), int(txt[5:7])
            first_next = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
            return first_next - timedelta(days=1)
        if re.fullmatch(r"\d{4}", txt):
            return date(int(txt), 12, 31)
    except ValueError:
        return None
    return None


_EFFECTIVE_NOTE_RE = re.compile(r"(?i)hiệu\s+lực\s+(?:thi\s+hành\s+)?(?:kể\s+)?từ(?:\s+ngày)?\s+(\d{1,2})/(\d{1,2})/(\d{4})")


def _regulation_applicable_from(meta: Mapping[str, Any]) -> date | None:
    """Date from which a regulation applies: an explicit ``effective`` field, else the
    "Hiệu lực từ dd/mm/yyyy" statement in its verified status note, never earlier than issuance.
    A document published but not yet in force is not a basis for an earlier memo."""
    issued = _latest_possible_date(meta.get("issued"))
    if issued is None:
        return None
    effective = _latest_possible_date(meta.get("effective"))
    if effective is None:
        m = _EFFECTIVE_NOTE_RE.search(_nfc(meta.get("status_note")))
        if m:
            try:
                effective = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                return None
    return max(issued, effective) if effective is not None else issued


def _regulation_doc_ids_at(sources: Mapping[str, Mapping[str, Any]], as_of: date | None) -> list[str]:
    """Regulation documents issued on or before ``as_of`` (undated ones are excluded when a cutoff applies)."""
    out = []
    for doc_id, meta in sources.items():
        if str(meta.get("kind") or "").lower() != "regulation":
            continue
        if as_of is not None:
            applies = _regulation_applicable_from(meta)
            if applies is None or applies > as_of:
                continue
        out.append(doc_id)
    return sorted(out)


def _retrieve_citations(
    retriever: HybridRetriever,
    queries: Sequence[str],
    *,
    rag_mode: str,
    max_passages: int,
    as_of: date | None = None,
) -> tuple[list[MemoCitation], str]:
    # Point-in-time: a historical memo must not cite a regulation issued after its cutoff.
    reg_doc_ids = _regulation_doc_ids_at(retriever.index.sources, as_of)
    # No regulation sources -> no regulatory citations (callers then return insufficient evidence).
    # Never fall back to an unfiltered search: a corporate disclosure must not become the legal basis.
    if not reg_doc_ids:
        return [], str(rag_mode)
    doc_filter = reg_doc_ids
    reg_doc_set = set(reg_doc_ids)

    best_hit_by_cid: dict[str, Hit] = {}
    per_query_cids: list[list[str]] = []
    modes_observed: list[str] = []

    for query in queries:
        res = retriever.search(query, k=3, mode=rag_mode, doc_ids=doc_filter)
        mode_obs = str(res.get("mode_used") or rag_mode)
        modes_observed.append(mode_obs)
        q_cids: list[str] = []
        for hit in res.get("hits") or []:
            if not isinstance(hit, Hit):
                continue
            cid = str(hit.chunk.get("chunk_id") or "").strip()
            if not cid:
                continue
            # Defence in depth: keep only hits whose source is a regulation, whatever the retriever did.
            if str(hit.chunk.get("doc_id") or "") not in reg_doc_set:
                continue
            if cid not in best_hit_by_cid or hit.score > best_hit_by_cid[cid].score:
                best_hit_by_cid[cid] = hit
            if cid not in q_cids:
                q_cids.append(cid)
        per_query_cids.append(q_cids)

    # Round-robin interleave across queries so every active trigger reserves a slot before truncation.
    selected_ids: list[str] = []
    selected_set: set[str] = set()
    max_depth = max((len(cids) for cids in per_query_cids), default=0)
    for depth in range(max_depth):
        for q_cids in per_query_cids:
            if len(selected_ids) >= max_passages:
                break
            if depth < len(q_cids):
                cid = q_cids[depth]
                if cid not in selected_set:
                    selected_set.add(cid)
                    selected_ids.append(cid)
        if len(selected_ids) >= max_passages:
            break

    citations: list[MemoCitation] = []
    for ref_idx, cid in enumerate(selected_ids, start=1):
        hit = best_hit_by_cid[cid]
        cit_meta = hit.to_citation()
        raw_text = _nfc(hit.chunk.get("text") or "")
        snippet = raw_text[:600].rstrip() if raw_text else None
        citations.append(
            MemoCitation(
                ref=ref_idx,
                chunk_id=str(cit_meta["chunk_id"]),
                doc_id=str(hit.chunk.get("doc_id") or "") or None,
                citation=str(cit_meta["citation"]),
                doc_title=str(cit_meta.get("doc_title") or "") or None,
                doc_number=str(cit_meta.get("doc_number") or "") or None,
                issuer=str(cit_meta.get("issuer") or "") or None,
                url=str(cit_meta.get("url") or "") or None,
                accessed=str(cit_meta.get("accessed") or "") or None,
                # The status note describes the source as of its access date (later amendments,
                # consolidation status); a memo dated before that must not see it.
                status_note=(
                    str(cit_meta.get("status_note") or "") or None
                    if as_of is None
                    or (
                        (acc := _latest_possible_date(cit_meta.get("accessed"))) is not None
                        and acc <= as_of
                    )
                    else None
                ),
                text=snippet,
                score=float(cit_meta["score"]) if cit_meta.get("score") is not None else None,
                bm25_rank=int(cit_meta["bm25_rank"]) if cit_meta.get("bm25_rank") is not None else None,
                vector_rank=int(cit_meta["vector_rank"]) if cit_meta.get("vector_rank") is not None else None,
            )
        )

    bm25_modes = [m for m in modes_observed if m.startswith("bm25")]
    if bm25_modes:
        mode_used = bm25_modes[0]
    elif modes_observed:
        mode_used = modes_observed[0]
    else:
        mode_used = "bm25"

    return citations, mode_used


# ---------------------------------------------------------------------------
# Public API: context builder, allowed numbers, validator, deterministic & LLM
# ---------------------------------------------------------------------------
def _scrub_citation_pii(citations: Sequence[MemoCitation], known_ids: Sequence[str]) -> list[MemoCitation]:
    """Retrieved evidence is external text: redact known identifiers from its prose fields and drop a
    citation whose identifying fields (citation label, number, url, ids) carry one; refs are renumbered."""
    # Legal text is full of small numbers, so numeric identifiers count only after an account cue
    # ("tài khoản", "khách hàng", "#", ...); non-numeric identifiers are matched as tokens.
    alpha_ids = [t for t in (_norm_id(x) for x in known_ids) if t and not t.isdigit()]
    kept: list[MemoCitation] = []
    for cit in citations:
        ident = " ".join(str(getattr(cit, k, None) or "") for k in ("citation", "doc_number", "url", "chunk_id", "doc_id"))
        if _contains_account_pii(ident, forbidden_ids=known_ids, numeric_requires_cue=True):
            continue
        updates: dict[str, Any] = {}
        unsafe = False
        for k in ("text", "doc_title", "status_note", "issuer"):
            val = getattr(cit, k, None)
            if val:
                red = _redact_account_identifiers(str(val), alpha_ids)
                if _contains_account_pii(red, forbidden_ids=known_ids, numeric_requires_cue=True):
                    unsafe = True
                    break
                if red != val:
                    updates[k] = red
        if unsafe:
            continue
        kept.append(cit.model_copy(update=updates) if updates else cit)
    return [c.model_copy(update={"ref": i}) for i, c in enumerate(kept, start=1)]


def _default_memo_retriever(rag_mode: str) -> HybridRetriever:
    """Configured retriever: real query embeddings for hybrid/vector modes when a Gemini key exists.

    Falls back to BM25 only when embeddings are unavailable (no key, or the retriever's own
    per-query degradation on quota/network errors).
    """
    embed = None
    if str(rag_mode).lower() != "bm25":
        key = (get_gemini_api_key() or "").strip()
        if key:
            from rag.embeddings import GeminiEmbedder

            embed = GeminiEmbedder(key).embed_query
    return HybridRetriever(load_index(), embed_query=embed)


def build_memo_context(
    as_of: date,
    *,
    proposals: Sequence[Mapping[str, Any] | Proposal | ProposalDraft],
    decisions: Sequence[Mapping[str, Any] | Decision] | None,
    prev_proposals: Sequence[Mapping[str, Any] | Proposal | ProposalDraft] | None = None,
    call_rows: Sequence[Mapping[str, Any] | CallRow],
    prev_call_rows: Sequence[Mapping[str, Any] | CallRow] | None = None,
    disclosures: pd.DataFrame | None = None,
    official_lists: pd.DataFrame | None = None,
    retriever: HybridRetriever | None = None,
    desk_cfg: Mapping[str, Any] | None = None,
    rag_mode: str | None = None,
    prev_session_date: date | None = None,
    call_rows_as_of: date | None = None,
    prev_call_rows_as_of: date | None = None,
) -> MemoContext:
    """Build causal, PII-free structured facts and retrieved regulation citations for ``as_of``."""
    as_of_d = _to_date(as_of)
    memo_cfg, disclosure_lookback_days = load_memo_config(desk_cfg)

    max_proposals = int(memo_cfg["max_proposals_in_prompt"])
    max_disclosures = int(memo_cfg["max_disclosures_in_prompt"])
    max_reg_passages = int(memo_cfg["max_reg_passages"])
    effective_rag_mode = str(rag_mode or memo_cfg["rag_mode"]).strip().lower()

    # Aggregate call rows first so known account identifiers can be redacted from free-text feeds.
    early_warning_summary, raw_account_ids = _summarize_early_warning(
        call_rows,
        prev_call_rows,
        as_of=as_of_d,
        call_rows_as_of=_to_date(call_rows_as_of) if call_rows_as_of is not None else None,
        prev_call_rows_as_of=_to_date(prev_call_rows_as_of) if prev_call_rows_as_of is not None else None,
        prev_session_date=_to_date(prev_session_date) if prev_session_date is not None else None,
    )
    known_ids_tuple = tuple(sorted(raw_account_ids))
    _reject_unsupported_account_ids(known_ids_tuple)

    proposals_summary, decisions_summary, prop_triggers = _summarize_proposals_and_decisions(
        proposals,
        decisions,
        prev_proposals,
        as_of_d,
        max_proposals,
        prev_session_date=_to_date(prev_session_date) if prev_session_date is not None else None,
    )
    official_summary, list_triggers = _summarize_official_lists(
        official_lists, as_of_d, max_proposals
    )
    disclosures_summary, disc_triggers = _summarize_disclosures(
        disclosures,
        as_of_d,
        disclosure_lookback_days,
        max_disclosures,
        known_account_ids=known_ids_tuple,
    )

    prompt_facts: dict[str, Any] = {
        "as_of": as_of_d.isoformat(),
        "proposals": proposals_summary,
        "decisions": decisions_summary,
        "early_warning": early_warning_summary,
        "official_ineligible": official_summary,
        "disclosures": disclosures_summary,
    }

    # Defensive assertion: fail closed if any account_id key, ACC_ token, or known account ID entered prompt_facts.
    _assert_no_account_pii(prompt_facts, forbidden_ids=known_ids_tuple)

    all_triggers = prop_triggers | list_triggers | disc_triggers
    queries = _build_regulation_queries(
        proposals_summary,
        early_warning_summary,
        official_summary,
        disclosures_summary,
        all_triggers,
    )

    active_retriever = retriever if retriever is not None else _default_memo_retriever(effective_rag_mode)
    citations, mode_used = _retrieve_citations(
        active_retriever,
        queries,
        rag_mode=effective_rag_mode,
        max_passages=max_reg_passages,
        as_of=as_of_d,
    )

    citations = _scrub_citation_pii(citations, known_ids_tuple)

    hash_payload = {
        "as_of": as_of_d.isoformat(),
        "prompt_facts": prompt_facts,
        "citation_chunk_ids": [c.chunk_id for c in citations],
    }
    prompt_hash = hashlib.sha256(
        json.dumps(hash_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return MemoContext(
        as_of=as_of_d,
        prompt_facts=prompt_facts,
        citations=citations,
        mode_used=mode_used,
        prompt_hash=prompt_hash,
        memo_cfg=memo_cfg,
        retrieval_queries=queries,
        known_account_ids=AccountIdGuard(known_ids_tuple),
    )


def collect_memo_allowed_numbers(ctx: MemoContext) -> list[str]:
    """Collect every grounded numeric token from ``prompt_facts`` and ``citations``."""
    raw_tokens: list[str] = []
    raw_tokens.extend(extract_numeric_tokens(ctx.as_of.isoformat()))
    raw_tokens.extend(_numbers_from(ctx.prompt_facts))

    for cit in ctx.citations:
        raw_tokens.append(str(cit.ref))
        for field_val in (cit.citation, cit.doc_number, cit.doc_title, cit.text, cit.status_note):
            if field_val:
                raw_tokens.extend(extract_numeric_tokens(str(field_val)))

    # Section indices ("1." .. "5." in the fixed titles) are NOT allowed globally: a bare "tăng 1" in prose
    # must be grounded in a fact. The validator strips the fixed title numbering before checking.

    deduped: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        cleaned = str(tok).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        deduped.append(cleaned)
    return deduped


# Measures whose figures must be bound to the measure named next to them (not just "some grounded
# number"): a draft that swaps margin-call and force-sell counts, reports decisions that were not
# attributed to the session, or flips the direction of a session change must fail validation.
# (name, keyword, level fact keys, signed delta fact key)
_BOUND_MEASURES: tuple[tuple[str, re.Pattern[str], tuple[str, ...], str | None], ...] = (
    ("margin_call_count", re.compile(r"gọi\s*ký\s*quỹ", re.I | re.U), ("margin_call_count",), "delta_margin_call_count"),
    ("force_sell_count", re.compile(r"giải\s*chấp", re.I | re.U), ("force_sell_count",), "delta_force_sell_count"),
    ("data_missing_count", re.compile(r"thiếu\s*dữ\s*liệu", re.I | re.U), ("data_missing_count",), "delta_data_missing_count"),
    ("warning_count", re.compile(r"cảnh\s*báo\s*sớm", re.I | re.U), ("warning_count",), "delta_warning_count"),
    ("shortfall_bn_vnd", re.compile(r"thiếu\s*hụt", re.I | re.U), ("total_shortfall_bn_vnd", "shortfall_bn_vnd", "total_shortfall_vnd"), "delta_shortfall_bn_vnd"),
    ("actionable_count", re.compile(r"cần\s*xử\s*lý", re.I | re.U), ("actionable_count",), "delta_actionable_count"),
    ("remove_count", re.compile(r"loại\s*bỏ", re.I | re.U), ("remove_count",), "delta_remove_count"),
    ("cut_ratio_count", re.compile(r"hạ\s*tỷ\s*lệ", re.I | re.U), ("cut_ratio_count",), "delta_cut_ratio_count"),
    ("restore_count", re.compile(r"khôi\s*phục", re.I | re.U), ("restore_count",), "delta_restore_count"),
    ("total_decisions", re.compile(r"lượt\s*xử\s*lý", re.I | re.U), ("total_decisions",), None),
    ("approve_count", re.compile(r"phê\s*duyệt", re.I | re.U), ("approve_count",), None),
    ("override_count", re.compile(r"ghi\s*đè", re.I | re.U), ("override_count",), None),
)
_NUM = r"(\d+(?:[.,]\d+)*)"
_DIR = r"(tăng|giảm)"
# Adverbs/particles allowed between a direction word and its figure ("tăng nhẹ 1", "giảm xuống còn 2").
_ADV = r"(?:\s+(?:nhẹ|mạnh|thêm|lên|xuống|khoảng|còn|đến|tới|được|là|ở\s+mức|mức)){0,3}"
_BOUND_FILLER = r"(?:tài\s*khoản\s*|mã\s*|đề\s*xuất\s*|lượt\s*)?(?:đang\s*|bị\s*|cần\s*)?"
_BOUND_NUM_BEFORE_RE = re.compile(
    rf"(?:{_DIR}{_ADV}\s+)?(?<![\d.,]){_NUM}(\s*%)?\s*{_BOUND_FILLER}$", re.IGNORECASE | re.UNICODE
)
_BOUND_NUM_AFTER_RE = re.compile(
    rf"^\s*(?:ký\s*quỹ\s*)?(?:[:=]|là)?\s*{_NUM}(?!\d|[.,]\d|\s*%)", re.IGNORECASE | re.UNICODE
)
_BOUND_DIR_RE = re.compile(rf"{_DIR}{_ADV}\s+{_NUM}(\s*%)?", re.IGNORECASE | re.UNICODE)
# A clause ends at ";", "(", a comma or full stop that is not a decimal/thousands separator.
_CLAUSE_END_RE = re.compile(r";|\(|\)|,(?!\d)|\.(?!\d)")
_EXCHANGE_MENTION_RE = re.compile(r"(?<![A-Za-z])(HOSE|HSX|HNX|UPCOM)(?![A-Za-z])", re.IGNORECASE)


def collect_bound_measure_values(facts: Any) -> dict[str, set[float]]:
    """Values each bound measure takes in the facts, by scope.

    ``name`` -> portfolio-level values, ``name@EX`` -> values for exchange ``EX`` (from ``by_exchange``),
    ``delta:name`` -> signed session changes (absent when the comparison is unavailable).
    """
    key_to_name: dict[str, list[str]] = {}
    delta_to_name: dict[str, str] = {}
    out: dict[str, set[float]] = {}
    for name, _, level_keys, delta_key in _BOUND_MEASURES:
        out[name] = set()
        for k in level_keys:
            key_to_name.setdefault(k, []).append(name)
        if delta_key:
            delta_to_name[delta_key] = name

    def _walk(obj: Any, scope: str | None) -> None:
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                if k == "by_exchange" and isinstance(v, Mapping):
                    for ex, sub in v.items():
                        _walk(sub, _norm_exchange(ex))
                    continue
                if not isinstance(v, bool):
                    num = _to_float_or_none(v)
                    if num is not None:
                        for name in key_to_name.get(k, ()):
                            out.setdefault(f"{name}@{scope}" if scope else name, set()).add(num)
                        if k in delta_to_name and scope is None:
                            out.setdefault("delta:" + delta_to_name[k], set()).add(num)
                        if k == "delta_shortfall_vnd" and scope is None:
                            out.setdefault("delta:shortfall_bn_vnd", set()).add(num)
                _walk(v, scope)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item, scope)

    _walk(facts, None)
    return out


_ANY_BOUND_KW_RE = re.compile("|".join(f"(?:{kw.pattern})" for _, kw, _, _ in _BOUND_MEASURES), re.IGNORECASE | re.UNICODE)


def _iter_bound_mentions(unit: str) -> Iterator[tuple[str, str | None, str | None, str, bool, str | None]]:
    """Every figure the prose binds to a measure: (name, exchange scope, direction, raw, is_pct, delta_key)."""
    for name, kw_re, _, delta_key in _BOUND_MEASURES:
        for m in kw_re.finditer(unit):
            # Scope: an exchange named earlier in the same clause binds the figure to that exchange.
            clause_start = 0
            for cm in _CLAUSE_END_RE.finditer(unit, 0, m.start()):
                if cm.group(0) in (";", "\n"):
                    clause_start = cm.end()
            ex_hits = list(_EXCHANGE_MENTION_RE.finditer(unit, clause_start, m.start()))
            scope = _norm_exchange(ex_hits[-1].group(1)) if ex_hits else None

            candidates: list[tuple[str | None, str, bool]] = []
            before = _BOUND_NUM_BEFORE_RE.search(unit[: m.start()])
            if before:
                candidates.append((before.group(1), before.group(2), bool(before.group(3))))
            # After the keyword: the rest of its clause, up to the next measure keyword.
            seg_end = len(unit)
            nxt = _CLAUSE_END_RE.search(unit, m.end())
            if nxt:
                seg_end = nxt.start()
            nkw = _ANY_BOUND_KW_RE.search(unit, m.end(), seg_end)
            if nkw:
                seg_end = nkw.start()
            segment = unit[m.end():seg_end]
            dm = _BOUND_DIR_RE.search(segment)
            if dm:
                candidates.append((dm.group(1), dm.group(2), bool(dm.group(3))))
            else:
                after = _BOUND_NUM_AFTER_RE.match(segment)
                if after:
                    candidates.append((None, after.group(1), False))
            for direction, raw, is_pct in candidates:
                yield name, scope, direction, raw, is_pct, delta_key


def _bound_measure_violations(unit: str, bound_values: Mapping[str, set[float]]) -> list[str]:
    errors: list[str] = []
    for name, scope, direction, raw, is_pct, delta_key in _iter_bound_mentions(unit):
        if name not in bound_values:
            continue
        deltas = bound_values.get("delta:" + name, set())
        levels = bound_values.get(f"{name}@{scope}", set()) if scope else bound_values.get(name, set())
        num = _to_float_or_none(raw.replace(",", "").rstrip("."))
        if num is None:
            errors.append(f"{name}={raw}")
            continue
        if direction:
            signed = num if direction.lower() == "tăng" else -num
            # A directional figure is a session change of THIS measure, never a percentage,
            # a level, a section index or another measure's change.
            if is_pct or delta_key is None or scope or not any(abs(signed - d) < 1e-9 for d in deltas):
                errors.append(f"{name}:{direction.lower()} {raw}{'%' if is_pct else ''}")
        elif is_pct:
            continue  # a percentage next to the keyword is not a count of this measure
        elif not any(abs(num - a) < 1e-9 for a in levels):
            errors.append(f"{name}{'@' + scope if scope else ''}={raw}")
    return errors


_CLAUSE_NUM_RE = re.compile(r"(?<![\d.,\[])(\d+(?:[.,]\d+)*)(?![\d\]]|[.,]\d)(\s*%)?")


_LEGAL_REF_CUE_RE = re.compile(
    r"(?:điều|khoản|điểm|mục|chương|phụ\s*lục|thông\s*tư|nghị\s*định|quyết\s*định|luật|số|ngày|tháng|năm)\s*$",
    re.IGNORECASE | re.UNICODE,
)


def _is_reference_number(text: str, start: int, end: int) -> bool:
    """Dates, document numbers ("87/QĐ", "2026-12-11") and article/clause references are not counts."""
    if (start > 0 and text[start - 1] in "/-") or (end < len(text) and text[end] in "/-"):
        return True
    return bool(_LEGAL_REF_CUE_RE.search(text[max(0, start - 20):start]))


def _clause_binding_violations(unit: str, bound_values: Mapping[str, set[float]]) -> list[str]:
    """Phrasing-independent swap check for human edits.

    Within each clause that names a measure, every figure (except percentages, dates and legal
    references) is assigned to the nearest measure keyword (the next one in the clause, else the
    previous one) and must be a value of THAT measure. "1 tài khoản phải giải chấp" therefore fails
    when 1 is the margin-call count, and "90 tài khoản phải gọi ký quỹ" fails even though 90 is a real
    figure elsewhere (the disclosure window), however the sentence is worded.
    """
    errors: list[str] = []
    bounds = [0, *[m.end() for m in _CLAUSE_END_RE.finditer(unit)], len(unit)]
    for start, end in zip(bounds, bounds[1:]):
        clause = unit[start:end]
        kws: list[tuple[int, str]] = []
        for name, kw_re, _, _ in _BOUND_MEASURES:
            kws.extend((m.start(), name) for m in kw_re.finditer(clause))
        if not kws:
            continue
        kws.sort()
        for nm in _CLAUSE_NUM_RE.finditer(clause):
            if nm.group(2):
                continue
            num = _to_float_or_none(nm.group(1).replace(",", ""))
            if num is None or _is_reference_number(clause, nm.start(), nm.end()):
                continue
            after = [k for k in kws if k[0] >= nm.end()]
            name = after[0][1] if after else max(kws)[1]
            allowed = {v for key, vals in bound_values.items() if key == name or key.startswith(name + "@") for v in vals}
            if num not in allowed:
                errors.append(f"{name}~{nm.group(1)}")
    return errors


def bound_measure_values_from_sections(
    sections: Sequence[MemoSection | Mapping[str, Any]],
    citations: Sequence[MemoCitation | Mapping[str, Any]] = (),
) -> dict[str, set[float]]:
    """Measure/value pairs stated in a memo that already passed the guard (its stored version).

    A maker edit is re-validated against these: the stored memo was checked against the real facts,
    so its pairings are true; an edit may reword or drop them, never re-bind a figure to another
    measure or scope. Every measure is present, so one the stored memo never stated cannot gain a
    figure in an edit.
    """
    out: dict[str, set[float]] = {name: set() for name, _, _, _ in _BOUND_MEASURES}
    bibliography = {_nfc(_bibliography_line(c)) for c in citations}
    for raw_sec in sections:
        get = (lambda k, c=raw_sec: c.get(k)) if isinstance(raw_sec, Mapping) else (lambda k, c=raw_sec: getattr(c, k, None))
        body = _nfc(get("body") or "")
        if str(get("id") or "") == "regulatory_basis":
            body = "\n".join(ln for ln in body.splitlines() if _nfc(ln.strip()) not in bibliography)
        for unit in _split_claim_units(body):
            for name, scope, direction, raw, is_pct, delta_key in _iter_bound_mentions(unit):
                num = _to_float_or_none(raw.replace(",", "").rstrip("."))
                if num is None or is_pct:
                    continue
                if direction:
                    if delta_key is not None and not scope:
                        out.setdefault("delta:" + name, set()).add(num if direction.lower() == "tăng" else -num)
                    continue
                out.setdefault(f"{name}@{scope}" if scope else name, set()).add(num)
    return out


def render_memo_markdown(sections: Sequence[MemoSection]) -> str:
    """Render memo sections into canonical Vietnamese Markdown."""
    return "\n\n".join(f"## {sec.title}\n\n{sec.body}" for sec in sections)


def _split_claim_units(body: str) -> list[str]:
    """Split Vietnamese prose into bullet lines / sentences without breaking 'Điều 3.' or decimals."""
    units: list[str] = []
    for raw_line in _nfc(body).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Protect 'Điều <N>.' and 'TP.HCM' before splitting on sentence terminators.
        protected = re.sub(r"(?i)(điều\s+\d+[a-zđ]?)\.", r"\1<DOT>", line)
        protected = re.sub(r"\bTP\.", "TP<DOT>", protected)
        parts = re.split(r"(?<=[.!?])\s+(?=[^\s])", protected)
        for part in parts:
            restored = part.replace("<DOT>", ".").strip()
            if restored:
                units.append(restored)
    return units


def validate_memo_output(
    sections: Sequence[MemoSection | Mapping[str, Any]],
    allowed_numbers: Iterable[str | int | float],
    citations: Sequence[MemoCitation | Mapping[str, Any]],
    bound_values: Mapping[str, set[float]] | None = None,
    strict_bindings: bool = False,
) -> MemoValidationResult:
    """Verify fixed sections, numeric grounding (with sign), citation resolution, and legal claim citations."""
    normalized_sections: list[MemoSection] = []
    by_id: dict[str, MemoSection] = {}
    missing_sections: list[str] = []
    citation_errors: list[str] = []

    for raw_sec in sections:
        if isinstance(raw_sec, MemoSection):
            sec_id = raw_sec.id
            title = raw_sec.title
            body = raw_sec.body
        elif isinstance(raw_sec, Mapping):
            sec_id = _nfc(raw_sec.get("id"))
            title = _nfc(raw_sec.get("title") or FIXED_MEMO_SECTION_TITLES.get(sec_id, sec_id))
            body = _nfc(raw_sec.get("body"))
        else:
            continue
        if not sec_id or not body:
            if sec_id and sec_id in FIXED_MEMO_SECTION_TITLES and sec_id not in missing_sections:
                missing_sections.append(sec_id)
            continue
        sec_obj = MemoSection(id=sec_id, title=title or sec_id, body=body)
        normalized_sections.append(sec_obj)
        by_id[sec_id] = sec_obj

    for required_id in FIXED_MEMO_SECTION_IDS:
        if required_id not in by_id or not by_id[required_id].body.strip():
            if required_id not in missing_sections:
                missing_sections.append(required_id)

    valid_refs: set[int] = set()
    passage_by_ref: dict[int, str] = {}
    bibliography_lines: set[str] = set()
    source_by_ref: dict[int, str] = {}
    for raw_cit in citations:
        get = (lambda k, c=raw_cit: c.get(k)) if isinstance(raw_cit, Mapping) else (lambda k, c=raw_cit: getattr(c, k, None))
        if get("ref") is None:
            continue
        ref = int(get("ref"))
        valid_refs.add(ref)
        passage_by_ref[ref] = _nfc(get("text") or "")
        source_by_ref[ref] = _nfc(f"{get('citation') or ''} {get('doc_number') or ''} {get('text') or ''}")
        bibliography_lines.add(_nfc(_bibliography_line(raw_cit)))

    allowed_list = list(allowed_numbers)
    checked_numbers: list[str] = []
    rejected_numbers: list[str] = []
    seen_rejected: set[str] = set()

    for sec in normalized_sections:
        _, chk, rej = verify_numeric_grounding(sec.body, allowed_list)
        checked_numbers.extend(chk)
        for r in rej:
            if r not in seen_rejected:
                seen_rejected.add(r)
                rejected_numbers.append(r)

    if normalized_sections:
        # Fixed titles carry structural numbering ("1. ..."), which is not a fact; check the rendered
        # Markdown with that numbering removed instead of allowing small integers everywhere.
        full_md = render_memo_markdown(
            [
                MemoSection(id=sec.id, title=re.sub(r"^\s*\d+\.\s*", "", sec.title), body=sec.body)
                for sec in normalized_sections
            ]
        )
        _, _, md_rej = verify_numeric_grounding(full_md, allowed_list)
        for r in md_rej:
            if r not in seen_rejected:
                seen_rejected.add(r)
                rejected_numbers.append(r)

    cited_refs_ordered: list[int] = []
    seen_cited_refs: set[int] = set()

    for sec in normalized_sections:
        sec_valid_refs: list[int] = []
        for match in _CITATION_REF_RE.finditer(sec.body):
            ref_num = int(match.group(1))
            if ref_num not in valid_refs:
                citation_errors.append(
                    f"Invalid citation reference [{ref_num}] in section '{sec.id}'"
                )
            else:
                sec_valid_refs.append(ref_num)
                if ref_num not in seen_cited_refs:
                    seen_cited_refs.add(ref_num)
                    cited_refs_ordered.append(ref_num)

        if sec.id == "regulatory_basis" and not sec_valid_refs:
            citation_errors.append(
                "Section 'regulatory_basis' must include at least one valid [n] citation"
            )

        # Only verbatim deterministic bibliography entries (in regulatory_basis) skip claim checks;
        # any other prose there, LLM-written or not, is validated like every other section.
        claim_body = sec.body
        if sec.id == "regulatory_basis":
            claim_body = "\n".join(
                ln for ln in sec.body.splitlines() if _nfc(ln.strip()) not in bibliography_lines
            )
        for unit_idx, unit in enumerate(_split_claim_units(claim_body), start=1):
            if bound_values:
                errs = _bound_measure_violations(unit, bound_values)
                if strict_bindings:
                    errs += _clause_binding_violations(unit, bound_values)
                for err in errs:
                    if err not in seen_rejected:
                        seen_rejected.add(err)
                        rejected_numbers.append(err)
            unit_refs = [int(m.group(1)) for m in _CITATION_REF_RE.finditer(unit)]
            valid_unit_refs = [r for r in unit_refs if r in valid_refs]
            if (_REGULATORY_CLAIM_RE.search(unit) or _NORMATIVE_CLAIM_RE.search(unit)) and not valid_unit_refs:
                citation_errors.append(
                    f"Uncited regulatory claim in section '{sec.id}' (unit {unit_idx})"
                )
            elif valid_unit_refs:
                # Every cited claim, in every section, must cite a passage on the claimed topic.
                for topic in _unsupported_claim_topics(unit, valid_unit_refs, passage_by_ref):
                    citation_errors.append(
                        f"Citation does not support {topic} claim in section '{sec.id}' (unit {unit_idx})"
                    )
                for what in _unsupported_cited_specifics(unit, valid_unit_refs, source_by_ref, passage_by_ref):
                    citation_errors.append(
                        f"Cited source does not contain {what} in section '{sec.id}' (unit {unit_idx})"
                    )

    passed = (
        len(missing_sections) == 0
        and len(rejected_numbers) == 0
        and len(citation_errors) == 0
    )
    return MemoValidationResult(
        passed=passed,
        checked_numbers=checked_numbers,
        rejected_numbers=rejected_numbers,
        citation_errors=citation_errors,
        missing_sections=missing_sections,
        cited_refs=cited_refs_ordered,
    )


_ELIGIBILITY_PASSAGE_RE = re.compile(
    r"(?i)(?:không\s+)?đủ\s+điều\s+kiện\s+(?:để\s+)?(?:giao\s+dịch\s+)?ký\s+quỹ"
    r"|điều\s+kiện\s+(?:giao\s+dịch\s+|chứng\s+khoán\s+)?ký\s+quỹ"
    r"|chứng\s+khoán\s+(?:được\s+)?(?:phép\s+)?giao\s+dịch\s+ký\s+quỹ"
    r"|danh\s+sách\s+chứng\s+khoán[^.]{0,80}ký\s+quỹ",
    re.UNICODE,
)
# (topic, claim pattern, passage pattern): a regulatory claim on a topic must cite a passage that
# actually talks about that topic (an existing-but-unrelated reference is a citation error).
_CLAIM_SUPPORT_TOPICS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "eligibility",
        re.compile(r"(?i)đủ\s+điều\s+kiện|danh\s+sách\s+(?:chứng\s+khoán|loại|không)", re.UNICODE),
        _ELIGIBILITY_PASSAGE_RE,
    ),
    (
        "maintenance_ratio",
        re.compile(r"(?i)(?:tỷ\s+lệ\s+)?ký\s+quỹ\s+duy\s+trì|tỷ\s+lệ\s+duy\s+trì", re.UNICODE),
        re.compile(r"(?i)duy\s+trì", re.UNICODE),
    ),
    (
        "initial_margin",
        re.compile(r"(?i)ký\s+quỹ\s+ban\s+đầu", re.UNICODE),
        re.compile(r"(?i)ban\s+đầu", re.UNICODE),
    ),
    (
        "force_sell",
        re.compile(r"(?i)giải\s+chấp|bán\s+(?:bắt\s+buộc|xử\s+lý)", re.UNICODE),
        re.compile(r"(?i)giải\s+chấp|bán\s+(?:bắt\s+buộc|xử\s+lý)|xử\s+lý\s+tài\s+sản|bán\s+chứng\s+khoán", re.UNICODE),
    ),
)


# Substantive regulatory assertions that need a citation even without a legal keyword
# ("Điều", "Thông tư", ...): maintenance-ratio rules, eligibility rules, and obligations to sell.
_NORMATIVE_CLAIM_RE = re.compile(
    r"(?i)(?:tỷ\s+lệ\s+)?ký\s+quỹ\s+duy\s+trì|tỷ\s+lệ\s+duy\s+trì"
    r"|(?:tỷ\s+lệ\s+)?ký\s+quỹ\s+ban\s+đầu"
    r"|(?:ký\s+quỹ|tỷ\s+lệ|cho\s+vay|dư\s+nợ)[^.;]{0,60}?(?:không\s+(?:được\s+)?(?:thấp|cao)\s+hơn|không\s+(?:được\s+)?vượt\s+quá|tối\s+thiểu|tối\s+đa)"
    r"|(?:không\s+(?:được\s+)?(?:thấp|cao)\s+hơn|không\s+(?:được\s+)?vượt\s+quá|tối\s+thiểu|tối\s+đa)[^.;]{0,60}?(?:ký\s+quỹ|tỷ\s+lệ|cho\s+vay|dư\s+nợ)"
    r"|đủ\s+điều\s+kiện\s+(?:để\s+)?(?:giao\s+dịch\s+)?ký\s+quỹ"
    r"|(?:phải|bắt\s+buộc|buộc)\s+(?:\w+\s+){0,3}?(?:giải\s+chấp|bán|nộp\s+(?:thêm\s+)?(?:tiền|ký\s+quỹ)|bổ\s+sung\s+ký\s+quỹ)",
    re.UNICODE,
)


def _bibliography_line(cit: MemoCitation | Mapping[str, Any]) -> str:
    """Deterministic bibliography entry for one citation (the only text exempt from claim-topic checks)."""
    get = (lambda k: cit.get(k)) if isinstance(cit, Mapping) else (lambda k: getattr(cit, k, None))
    citation = str(get("citation") or "")
    doc_desc = get("doc_title") or citation
    doc_number = get("doc_number")
    num_part = f" (số hiệu {doc_number})" if doc_number and doc_number != "—" else ""
    note = get("status_note")
    clean_note = str(note).rstrip(".").replace(". ", "; ") if note else ""
    note_part = f" — Lưu ý: {clean_note}" if clean_note else ""
    return f"- [{get('ref')}] {citation}: {doc_desc}{num_part}{note_part}."


_ARTICLE_MENTION_RE = re.compile(r"(?i)(?<!\w)điều\s+(\d+[a-zđ]?)(?!\w)", re.UNICODE)
_DOC_NUMBER_RE = re.compile(r"(?<![\w/])(\d+/(?:\d{4}/)?(?:QĐ|TT|NĐ|QH|NQ)[\w\-]*)", re.UNICODE)
_PCT_RE = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*%")
_RULE_TOPIC_RE = re.compile(
    r"(?i)ký\s+quỹ\s+(?:duy\s+trì|ban\s+đầu)|tỷ\s+lệ\s+duy\s+trì|không\s+(?:được\s+)?(?:thấp|cao)\s+hơn"
    r"|không\s+(?:được\s+)?vượt\s+quá|tối\s+(?:thiểu|đa)",
    re.UNICODE,
)


def _unsupported_cited_specifics(
    unit: str, refs: Sequence[int], source_by_ref: Mapping[int, str], passage_by_ref: Mapping[int, str]
) -> list[str]:
    """Article numbers, document numbers and (in rule statements) percentages attributed to a citation
    must appear in the cited source itself: a 40% maintenance claim cannot cite a 30% passage."""
    srcs = [source_by_ref.get(r, "") for r in refs]
    errs: list[str] = []
    for m in _ARTICLE_MENTION_RE.finditer(unit):
        art = m.group(1)
        if not any(re.search(rf"(?i)(?<!\w)điều\s+{re.escape(art)}(?!\w)", src) for src in srcs):
            errs.append(f"Điều {art}")
    for m in _DOC_NUMBER_RE.finditer(unit):
        num = m.group(1)
        if not any(num.lower() in src.lower() for src in srcs):
            errs.append(num)
    if _RULE_TOPIC_RE.search(unit):
        passages = [passage_by_ref.get(r, "") for r in refs]
        for m in _PCT_RE.finditer(unit):
            val = m.group(1).replace(",", ".")
            pat = rf"(?<![\d.,]){re.escape(val)}(?:[.,]0+)?\s*%"
            if not any(re.search(pat, p.replace(",", ".")) for p in passages):
                errs.append(f"{m.group(1)}%")
    return errs


def _unsupported_claim_topics(unit: str, refs: Sequence[int], passage_by_ref: Mapping[int, str]) -> list[str]:
    errs = []
    for topic, claim_re, passage_re in _CLAIM_SUPPORT_TOPICS:
        if claim_re.search(unit) and not any(passage_re.search(passage_by_ref.get(r, "")) for r in refs):
            errs.append(topic)
    return errs


def _pick_citation_ref(citations: Sequence[MemoCitation], *keywords: str) -> int | None:
    """Return the first citation ref matching any keyword, or ``None`` (never an unrelated fallback)."""
    if not citations:
        return None
    for kw in keywords:
        kw_l = kw.lower()
        for cit in citations:
            haystack = f"{cit.doc_id or ''} {cit.doc_number or ''} {cit.citation} {cit.text or ''}".lower()
            if kw_l in haystack:
                return cit.ref
    return None


def _pick_eligibility_citation_ref(citations: Sequence[MemoCitation]) -> int | None:
    """Return a citation ref that genuinely supports margin eligibility criteria, or ``None``."""
    # Selected by what the passage says (the substantive eligibility provision), never by document
    # number alone: e.g. 1205/QĐ-UBCK's entry-into-force article is not eligibility evidence.
    for cit in citations:
        if _ELIGIBILITY_PASSAGE_RE.search(_nfc(cit.text or "")):
            return cit.ref
    return None


def _insufficient_evidence_result(
    ctx: MemoContext,
    *,
    message: str,
    citation_errors: Sequence[str] = (),
    rejected_numbers: Sequence[str] = (),
    missing_sections: Sequence[str] = (),
    pre_fallback_guard_passed: bool | None = None,
) -> InsufficientRegulatoryEvidence:
    cit_errs = _scrub_diagnostics(citation_errors, ctx.known_account_ids)
    rej_nums = _scrub_diagnostics(rejected_numbers, ctx.known_account_ids)
    miss_secs = _scrub_diagnostics(missing_sections, ctx.known_account_ids)
    return InsufficientRegulatoryEvidence(
        as_of=ctx.as_of,
        reason="insufficient_regulatory_evidence",
        message=message,
        guard_meta=MemoGuardMeta(
            source="insufficient_regulatory_evidence",
            guard_passed=False,
            repaired=False,
            rejected_numbers=rej_nums,
            citation_errors=cit_errs,
            missing_sections=miss_secs,
            mode_used=ctx.mode_used,
        ),
        prompt_hash=ctx.prompt_hash,
        citation_errors=cit_errs,
        rejected_numbers=rej_nums,
        missing_sections=miss_secs,
        pre_fallback_guard_passed=pre_fallback_guard_passed,
    )


def build_deterministic_memo(ctx: MemoContext) -> MemoGenerationResult:
    """Build a strictly grounded deterministic Vietnamese memo, or report insufficient regulatory evidence."""
    if not ctx.citations:
        return _insufficient_evidence_result(
            ctx,
            message="Không truy xuất được đoạn văn bản quy phạm pháp lý phù hợp để lập mục cơ sở pháp lý.",
            citation_errors=["Section 'regulatory_basis' must include at least one valid [n] citation"],
        )

    facts = ctx.prompt_facts
    props = facts["proposals"]
    decs = facts["decisions"]
    calls = facts["early_warning"]
    official = facts["official_ineligible"]
    discs = facts["disclosures"]

    elig_ref = _pick_eligibility_citation_ref(ctx.citations)
    elig_tag = f" [{elig_ref}]" if elig_ref is not None else ""

    # Section 1: market_overview
    s1_lines: list[str] = [
        (
            f"- Phiên ngày {ctx.as_of.isoformat()} ghi nhận tổng {props['total_proposals']} đề xuất "
            f"danh mục ký quỹ, trong đó có {props['actionable_count']} đề xuất cần xử lý "
            f"(loại bỏ: {props['remove_count']}, hạ tỷ lệ: {props['cut_ratio_count']}, "
            f"khôi phục: {props['restore_count']})."
        )
    ]
    if not official.get("available", True):
        s1_lines.append(
            f"- Dữ liệu danh sách hạn chế giao dịch ký quỹ của Sở chưa được cung cấp cho phiên {ctx.as_of.isoformat()} (thiếu nguồn dữ liệu)."
        )
    elif (official.get("official_ineligible_count") or 0) > 0:
        ex_parts = [f"{ex}: {cnt}" for ex, cnt in official["by_exchange"].items()]
        ex_note = f" ({', '.join(ex_parts)})" if ex_parts else ""
        if elig_ref is not None:
            s1_lines.append(
                f"- Danh sách chứng khoán không đủ điều kiện giao dịch ký quỹ của Sở hiện có "
                f"{official['official_ineligible_count']} mã{ex_note}{elig_tag}."
            )
        else:
            s1_lines.append(
                f"- Danh sách hạn chế giao dịch ký quỹ công bố bởi Sở hiện có "
                f"{official['official_ineligible_count']} mã{ex_note}."
            )
    if props["has_previous_session"]:
        s1_lines.append(
            f"- So với phiên trước, số đề xuất cần xử lý {_fmt_delta_vi(props['delta_actionable_count'])} "
            f"(loại bỏ {_fmt_delta_vi(props['delta_remove_count'])}, "
            f"hạ tỷ lệ {_fmt_delta_vi(props['delta_cut_ratio_count'])}, "
            f"khôi phục {_fmt_delta_vi(props['delta_restore_count'])})."
        )
    if calls["has_previous_session"]:
        s1_lines.append(
            f"- Nhóm tài khoản cảnh báo sớm {_fmt_delta_vi(calls['delta_warning_count'])}; "
            + (
                f"tổng thiếu hụt ký quỹ {_fmt_shortfall_delta(calls)}."
                if calls.get("delta_shortfall_bn_vnd") is not None
                else "chưa so sánh được tổng thiếu hụt ký quỹ do thiếu dữ liệu định giá."
            )
        )
    else:
        s1_lines.append(
            f"- Danh mục tín dụng ghi nhận {calls['warning_count']} tài khoản cảnh báo sớm "
            f"với tổng thiếu hụt {_fmt_shortfall_total(calls)}."
        )

    # Section 2: proposals_and_decisions
    s2_lines: list[str] = [
        (
            f"- Phân bổ đề xuất: {props['remove_count']} mã loại bỏ "
            f"(gồm {props['regulatory_remove_count']} mã theo danh sách Sở), "
            f"{props['cut_ratio_count']} mã hạ tỷ lệ, {props['restore_count']} mã khôi phục, "
            f"{props['no_change_count']} mã giữ nguyên."
        ),
        (
            f"- Tiến độ xử lý của bàn rủi ro: {decs['total_decisions']} lượt xử lý "
            f"(phê duyệt: {decs['approve_count']}, ghi đè: {decs['override_count']})."
            if decs.get("available", True)
            else "- Tiến độ xử lý của bàn rủi ro: chưa xác minh được dữ liệu xử lý của phiên."
        ),
    ]
    if (props.get("missing_ratio_count") or 0) > 0:
        s2_lines.append(
            f"- Lưu ý dữ liệu: {props['missing_ratio_count']} đề xuất thiếu tỷ lệ ký quỹ hiện tại hoặc đề xuất (chưa xác định)."
        )
    top_actionable = props.get("top_actionable") or []
    if top_actionable:
        for item in top_actionable[:8]:
            act_label = _ACTION_LABELS_VI.get(item["action"], item["action"])
            prob_part = (
                f", xác suất rủi ro {item['p_ineligible_next']:.4f}"
                if item.get("p_ineligible_next") is not None
                else ""
            )
            if item.get("is_regulatory"):
                reg_note = (
                    f" (diện không đủ điều kiện{elig_tag})"
                    if elig_ref is not None
                    else " (theo danh sách hạn chế của Sở)"
                )
            else:
                reg_note = ""
            missing_ratio_note = (
                " (thiếu dữ liệu tỷ lệ)"
                if item["current_ratio_pct"] is None or item["proposed_ratio_pct"] is None
                else ""
            )
            s2_lines.append(
                f"- {item['ticker']} ({item['exchange']}): {act_label} từ "
                f"{_fmt_ratio(item['current_ratio_pct'])} về {_fmt_ratio(item['proposed_ratio_pct'])}"
                f"{missing_ratio_note}{prob_part}{reg_note}."
            )
    else:
        s2_lines.append("- Không có đề xuất thay đổi tỷ lệ ký quỹ mới trong phiên.")

    # Section 3: early_warning_calls (strictly aggregated, zero account_id)
    s3_lines: list[str] = [
        (
            # Never put a count right after an account cue ("tài khoản:"): a count equal to a numeric
            # account ID would then read as that ID (and the leak check would rightly reject it).
            f"- Tổng hợp danh mục gồm {calls['total_accounts']} tài khoản, trong đó "
            f"{calls['margin_call_count']} tài khoản gọi ký quỹ, "
            f"{calls['force_sell_count']} tài khoản giải chấp, "
            f"{calls['newly_crossing_count']} tài khoản mới vượt ngưỡng, "
            f"{calls['data_missing_count']} tài khoản thiếu dữ liệu định giá."
        ),
        f"- Tổng giá trị thiếu hụt ký quỹ ước tính dưới kịch bản kiểm tra sức chịu đựng"
        + (" (chỉ gồm các tài khoản có định giá)" if calls.get("data_missing_count") else "")
        + f": {_fmt_shortfall_total(calls)}.",
    ]
    if calls.get("by_exchange"):
        ex_bits = [
            f"{ex}: {b['margin_call_count']} gọi ký quỹ, {b['force_sell_count']} giải chấp ({_fmt_bn(b['shortfall_bn_vnd'])} tỷ VND)"
            for ex, b in calls["by_exchange"].items()
        ]
        s3_lines.append("- Phân bổ theo sàn: " + "; ".join(ex_bits) + ".")
    if calls["has_previous_session"]:
        s3_lines.append(
            f"- Biến động so với phiên trước: gọi ký quỹ {_fmt_delta_vi(calls['delta_margin_call_count'])}, "
            f"giải chấp {_fmt_delta_vi(calls['delta_force_sell_count'])}, "
            + (
                f"thiếu hụt {_fmt_shortfall_delta(calls)}."
                if calls.get("delta_shortfall_bn_vnd") is not None
                else "thiếu hụt chưa so sánh được do thiếu dữ liệu định giá."
            )
        )

    # Section 4: disclosures_and_watch
    s4_lines: list[str] = []
    if not discs.get("available", True):
        s4_lines.append(
            f"- Dữ liệu công bố thông tin chưa được cung cấp cho phiên {ctx.as_of.isoformat()} "
            "(thiếu nguồn dữ liệu, không thể xác nhận trạng thái sự kiện công bố thông tin)."
        )
    elif (discs.get("total_disclosures_in_window") or 0) > 0:
        s4_lines.append(
            f"- Trong cửa sổ {discs['lookback_days']} ngày tính đến {ctx.as_of.isoformat()} ghi nhận "
            f"{discs['total_disclosures_in_window']} sự kiện công bố thông tin "
            f"(riêng ngày {ctx.as_of.isoformat()}: {discs['today_disclosures_count']} sự kiện)."
        )
        for ev in (discs.get("recent") or [])[:6]:
            ev_label = _EVENT_TYPE_LABELS_VI.get(ev["event_type"], ev["event_type"])
            ex_suffix = f" ({ev['exchange']})" if ev.get("exchange") else ""
            s4_lines.append(f"- {ev['event_date']} | {ev['ticker']}{ex_suffix}: {ev_label}.")
    else:
        s4_lines.append(
            f"- Không ghi nhận sự kiện công bố thông tin bất thường trong cửa sổ {discs['lookback_days']} ngày đến {ctx.as_of.isoformat()}."
        )

    if not official.get("available", True):
        s4_lines.append(
            f"- Dữ liệu danh sách hạn chế ký quỹ của Sở chưa được cung cấp cho phiên {ctx.as_of.isoformat()}."
        )
    else:
        if official.get("newly_added_tickers"):
            tickers_str = ", ".join(official["newly_added_tickers"][:10])
            if elig_ref is not None:
                s4_lines.append(
                    f"- Mã mới bổ sung vào danh sách không đủ điều kiện ký quỹ: {tickers_str}{elig_tag}."
                )
            else:
                s4_lines.append(
                    f"- Mã mới bổ sung vào danh sách hạn chế ký quỹ của Sở: {tickers_str}."
                )
        if official.get("newly_removed_tickers"):
            tickers_str = ", ".join(official["newly_removed_tickers"][:10])
            if elig_ref is not None:
                s4_lines.append(
                    f"- Mã mới đưa ra khỏi danh sách không đủ điều kiện ký quỹ: {tickers_str}{elig_tag}."
                )
            else:
                s4_lines.append(
                    f"- Mã mới đưa ra khỏi danh sách hạn chế ký quỹ của Sở: {tickers_str}."
                )

    # Section 5: regulatory_basis
    s5_lines: list[str] = []
    for cit in ctx.citations:
        s5_lines.append(_bibliography_line(cit))

    section_bodies = {
        "market_overview": "\n".join(s1_lines),
        "proposals_and_decisions": "\n".join(s2_lines),
        "early_warning_calls": "\n".join(s3_lines),
        "disclosures_and_watch": "\n".join(s4_lines),
        "regulatory_basis": "\n".join(s5_lines),
    }
    sections = [
        MemoSection(id=sec_id, title=title, body=section_bodies[sec_id])
        for sec_id, title in FIXED_MEMO_SECTIONS
    ]
    allowed_numbers = collect_memo_allowed_numbers(ctx)
    validation = validate_memo_output(
        sections, allowed_numbers, ctx.citations, bound_values=collect_bound_measure_values(ctx.prompt_facts)
    )
    rendered = render_memo_markdown(sections)

    if not validation.passed:
        return _insufficient_evidence_result(
            ctx,
            message="Bản nháp xác định không đạt kiểm tra căn cứ quy định và số liệu.",
            citation_errors=validation.citation_errors,
            rejected_numbers=validation.rejected_numbers,
            missing_sections=validation.missing_sections,
        )

    if any(
        _contains_account_pii(
            _strip_valid_citation_markers(sec.body, ctx.citations),
            forbidden_ids=ctx.known_account_ids,
            numeric_requires_cue=True,
        )
        for sec in sections
    ):
        raise ValueError("Forbidden customer account identifier leaked into deterministic memo output")

    return MemoDraft(
        as_of=ctx.as_of,
        title=f"Bản tin rủi ro ký quỹ ngày {ctx.as_of.isoformat()}",
        source_kind=MemoSourceKind.DETERMINISTIC_TEMPLATE,
        sections=sections,
        rendered_markdown=rendered,
        citations=list(ctx.citations),
        allowed_numbers=allowed_numbers,
        guard_meta=MemoGuardMeta(
            source="deterministic_template",
            guard_passed=True,
            repaired=False,
            rejected_numbers=[],
            citation_errors=[],
            missing_sections=[],
            mode_used=ctx.mode_used,
        ),
        prompt_hash=ctx.prompt_hash,
        pre_fallback_guard_passed=None,
    )


def build_memo_llm_prompt(ctx: MemoContext) -> str:
    """Serialize PII-checked facts and citations into the LLM user prompt."""
    _assert_no_account_pii(ctx.prompt_facts, forbidden_ids=ctx.known_account_ids)
    facts_json = json.dumps(ctx.prompt_facts, ensure_ascii=False, indent=2, sort_keys=True)
    citation_lines: list[str] = []
    for cit in ctx.citations:
        excerpt = (cit.text or "").replace("\n", " ")[:420]
        citation_lines.append(
            f"[{cit.ref}] {cit.citation} | {cit.doc_number or ''} | {cit.doc_title or ''} | {excerpt}"
        )
    citations_block = "\n".join(citation_lines) if citation_lines else "(Không có trích dẫn)"
    if _contains_account_pii(citations_block, forbidden_ids=ctx.known_account_ids, numeric_requires_cue=True):
        raise ValueError("Forbidden customer account identifier detected in memo citation evidence")
    prompt = (
        f"Soạn Bản tin rủi ro ký quỹ ngày {ctx.as_of.isoformat()} bằng tiếng Việt theo đúng 5 khóa JSON cố định.\n\n"
        f"PROMPT_FACTS:\n{facts_json}\n\n"
        f"CITATIONS:\n{citations_block}\n"
    )
    # Verify serialized prompt has zero account_id / ACC_ tokens (facts already structurally checked above).
    if _ACCOUNT_KEY_RE.search(prompt) or _ACC_TOKEN_RE.search(prompt):
        raise ValueError("Forbidden account identifier token detected in memo LLM prompt")
    return prompt


def _parse_llm_sections_json(raw_text: str) -> tuple[list[MemoSection], list[str]]:
    """Parse strict JSON keyed by fixed section IDs; return ``(sections, parse_errors)``."""
    cleaned = raw_text.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except ValueError as exc:
        return [], [f"Invalid JSON output: {exc}"]

    if not isinstance(parsed, Mapping):
        return [], ["LLM output JSON must be an object keyed by fixed section IDs"]

    sections: list[MemoSection] = []
    for sec_id, title in FIXED_MEMO_SECTIONS:
        val = parsed.get(sec_id)
        if isinstance(val, str) and val.strip():
            sections.append(MemoSection(id=sec_id, title=title, body=_nfc(val)))
    return sections, []


def _build_repair_suffix(
    prior_text: str,
    validation: MemoValidationResult,
    extra_errors: Sequence[str],
    *,
    known_account_ids: Iterable[str] = (),
    had_pii_violation: bool = False,
) -> str:
    """Build repair feedback strictly from structured diagnostics without raw unredacted excerpts."""
    issues: list[str] = []
    if validation.missing_sections:
        issues.append("Thiếu mục bắt buộc: " + ", ".join(validation.missing_sections))
    if validation.rejected_numbers:
        issues.append("Số liệu không khớp dữ liệu hoặc sai dấu: " + ", ".join(validation.rejected_numbers[:12]))
    if validation.citation_errors:
        issues.append("Lỗi trích dẫn quy định: " + "; ".join(validation.citation_errors[:6]))
    if extra_errors:
        issues.append("Lỗi cấu trúc/bảo mật: " + "; ".join(extra_errors[:4]))

    if had_pii_violation:
        prior_block = "(Đã ẩn bản nháp trước do vi phạm quy tắc bảo mật định danh tài khoản.)"
    else:
        prior_block = _redact_account_identifiers(prior_text[:3000], known_account_ids)

    return (
        "\nBẢN NHÁP TRƯỚC BỊ TỪ CHỐI VÌ CÁC LỖI SAU:\n"
        + "\n".join(f"- {iss}" for iss in issues)
        + f"\n\nBản nháp trước:\n{prior_block}\n\n"
        "Hãy viết lại DUY NHẤT một đối tượng JSON hợp lệ với đủ 5 khóa cố định, "
        "chỉ dùng đúng số liệu từ PROMPT_FACTS/CITATIONS (đúng dấu tăng/giảm), "
        "gắn trích dẫn [n] hợp lệ cho mọi phát biểu pháp lý và mục regulatory_basis, "
        "và không đề cập bất kỳ mã định danh tài khoản khách hàng nào."
    )


def generate_daily_memo(
    ctx: MemoContext,
    *,
    use_llm: bool | None = None,
    api_key: str | None = None,
    generator_fn: Callable[..., dict[str, Any]] | None = None,
) -> MemoGenerationResult:
    """Generate the daily risk memo.

    Default: the deterministic Vietnamese template (every sentence and number generated from facts).
    The Gemini path (1 repair turn, deterministic fallback) runs only when ``use_llm=True`` is passed
    or ``memo.llm_enabled`` is true in config; it is experimental and off by default.
    """
    # Without retrieved regulatory passages, neither LLM nor deterministic drafting can pass validation.
    if not ctx.citations:
        return build_deterministic_memo(ctx)

    llm_on = bool(ctx.memo_cfg.get("llm_enabled", False)) if use_llm is None else bool(use_llm)
    if not llm_on:
        return build_deterministic_memo(ctx)

    if api_key is not None:
        resolved_key = api_key.strip()
        if not resolved_key:
            return build_deterministic_memo(ctx)
    elif generator_fn is not None:
        # Injected generators (tests, offline runs) never trigger credential discovery.
        resolved_key = ""
    else:
        resolved_key = get_gemini_api_key().strip()
        if not resolved_key:
            return build_deterministic_memo(ctx)

    allowed_numbers = collect_memo_allowed_numbers(ctx)
    base_prompt = build_memo_llm_prompt(ctx)
    gen = generator_fn or gemini_generate

    total_budget_s = max(
        0.0,
        float(ctx.memo_cfg.get("llm_total_budget_seconds", DEFAULT_MEMO_CONFIG["llm_total_budget_seconds"])),
    )
    per_call_timeout = float(ctx.memo_cfg.get("llm_timeout_seconds", DEFAULT_MEMO_CONFIG["llm_timeout_seconds"]))
    deadline = time.monotonic() + total_budget_s

    def _call_llm(prompt_text: str, remaining_budget_s: float) -> dict[str, Any]:
        if _ACCOUNT_KEY_RE.search(prompt_text) or _ACC_TOKEN_RE.search(prompt_text):
            raise ValueError("Forbidden account identifier token detected in memo LLM prompt")
        call_opts: dict[str, Any] = {
            "system_instruction": MEMO_SYSTEM_PROMPT,
            "temperature": float(ctx.memo_cfg.get("llm_temperature", DEFAULT_MEMO_CONFIG["llm_temperature"])),
            "max_output_tokens": int(
                ctx.memo_cfg.get("llm_max_output_tokens", DEFAULT_MEMO_CONFIG["llm_max_output_tokens"])
            ),
            "timeout": min(per_call_timeout, remaining_budget_s),
            "total_budget_s": remaining_budget_s,
        }
        if resolved_key:
            call_opts.setdefault("api_key", resolved_key)
        try:
            return gen(prompt_text, **call_opts)
        except Exception as exc:  # pragma: no cover - defensive fallback on transport errors
            return {"text": None, "model": None, "status": None, "latency_ms": None, "error": type(exc).__name__}

    def _fallback(
        *,
        source: str,
        rejected_numbers: list[str],
        citation_errors: list[str],
        missing_sections: list[str],
        pre_fallback_passed: bool | None,
    ) -> MemoGenerationResult:
        rejected_numbers = _scrub_diagnostics(rejected_numbers, ctx.known_account_ids)
        citation_errors = _scrub_diagnostics(citation_errors, ctx.known_account_ids)
        missing_sections = _scrub_diagnostics(missing_sections, ctx.known_account_ids)
        det = build_deterministic_memo(ctx)
        if not isinstance(det, MemoDraft):
            return InsufficientRegulatoryEvidence(
                as_of=det.as_of,
                reason=det.reason,
                message=det.message,
                guard_meta=det.guard_meta,
                prompt_hash=det.prompt_hash,
                citation_errors=det.citation_errors or citation_errors,
                rejected_numbers=det.rejected_numbers or rejected_numbers,
                missing_sections=det.missing_sections or missing_sections,
                pre_fallback_guard_passed=pre_fallback_passed,
            )
        return MemoDraft(
            as_of=det.as_of,
            title=det.title,
            source_kind=MemoSourceKind.DETERMINISTIC_TEMPLATE,
            sections=det.sections,
            rendered_markdown=det.rendered_markdown,
            citations=det.citations,
            allowed_numbers=det.allowed_numbers,
            guard_meta=MemoGuardMeta(
                source=source,
                guard_passed=True,
                repaired=False,
                rejected_numbers=rejected_numbers,
                citation_errors=citation_errors,
                missing_sections=missing_sections,
                mode_used=ctx.mode_used,
            ),
            prompt_hash=det.prompt_hash,
            pre_fallback_guard_passed=pre_fallback_passed,
        )

    def _evaluate_candidate(
        candidate_text: str,
    ) -> tuple[list[MemoSection], str, MemoValidationResult, list[str], bool]:
        sections, parse_errors = _parse_llm_sections_json(candidate_text)
        extra_errors = list(parse_errors)
        rendered = render_memo_markdown(sections) if sections else ""

        # Check PII on raw text, every decoded section, AND final rendered Markdown.
        # Check the raw candidate and every decoded section body. Fixed section titles are trusted
        # template text and valid [n] markers are generated citations, so neither is scanned
        # (a numeric account ID equal to a section/citation number must not reject a clean draft).
        pii_found = _contains_account_pii(
            _strip_valid_citation_markers(candidate_text, ctx.citations), forbidden_ids=ctx.known_account_ids
        )
        if not pii_found:
            for sec in sections:
                if _contains_account_pii(
                    _strip_valid_citation_markers(sec.body, ctx.citations), forbidden_ids=ctx.known_account_ids
                ):
                    pii_found = True
                    break

        if pii_found:
            extra_errors.append("Forbidden customer account identifier detected in LLM output")

        val = validate_memo_output(
        sections, allowed_numbers, ctx.citations, bound_values=collect_bound_measure_values(ctx.prompt_facts)
    )
        return sections, rendered, val, extra_errors, pii_found

    rem1 = deadline - time.monotonic()
    if rem1 <= 0.0:
        return _fallback(
            source="deterministic_fallback_llm_unavailable",
            rejected_numbers=[],
            citation_errors=[],
            missing_sections=[],
            pre_fallback_passed=None,
        )

    resp1 = _call_llm(base_prompt, rem1)
    text1 = str(resp1.get("text") or "").strip() if isinstance(resp1, Mapping) else ""
    if not text1:
        return _fallback(
            source="deterministic_fallback_llm_unavailable",
            rejected_numbers=[],
            citation_errors=[],
            missing_sections=[],
            pre_fallback_passed=None,
        )

    sections1, rendered1, val1, extra1, pii1 = _evaluate_candidate(text1)
    if val1.passed and not extra1 and not pii1:
        return MemoDraft(
            as_of=ctx.as_of,
            title=f"Bản tin rủi ro ký quỹ ngày {ctx.as_of.isoformat()}",
            source_kind=MemoSourceKind.GEMINI,
            sections=sections1,
            rendered_markdown=rendered1,
            citations=list(ctx.citations),
            allowed_numbers=allowed_numbers,
            guard_meta=MemoGuardMeta(
                source="gemini",
                guard_passed=True,
                repaired=False,
                rejected_numbers=[],
                citation_errors=[],
                missing_sections=[],
                mode_used=ctx.mode_used,
            ),
            prompt_hash=ctx.prompt_hash,
            pre_fallback_guard_passed=True,
        )

    # Exactly 1 repair turn within the remaining memo-level deadline.
    rem2 = deadline - time.monotonic()
    if rem2 <= 0.0:
        return _fallback(
            source="deterministic_fallback_guard_rejected",
            rejected_numbers=val1.rejected_numbers,
            citation_errors=val1.citation_errors,
            missing_sections=val1.missing_sections,
            pre_fallback_passed=False,
        )

    repair_suffix = _build_repair_suffix(
        text1,
        val1,
        extra1,
        known_account_ids=ctx.known_account_ids,
        had_pii_violation=pii1,
    )
    # If the repair suffix is still unsafe for any reason, route directly to deterministic fallback.
    try:
        _assert_no_account_pii(repair_suffix, forbidden_ids=ctx.known_account_ids)
    except ValueError:
        return _fallback(
            source="deterministic_fallback_guard_rejected",
            rejected_numbers=val1.rejected_numbers,
            citation_errors=val1.citation_errors,
            missing_sections=val1.missing_sections,
            pre_fallback_passed=False,
        )

    repair_prompt = f"{base_prompt}{repair_suffix}"
    try:
        resp2 = _call_llm(repair_prompt, rem2)
    except ValueError:
        return _fallback(
            source="deterministic_fallback_guard_rejected",
            rejected_numbers=val1.rejected_numbers,
            citation_errors=val1.citation_errors,
            missing_sections=val1.missing_sections,
            pre_fallback_passed=False,
        )

    text2 = str(resp2.get("text") or "").strip() if isinstance(resp2, Mapping) else ""
    if text2:
        sections2, rendered2, val2, extra2, pii2 = _evaluate_candidate(text2)
        if val2.passed and not extra2 and not pii2:
            return MemoDraft(
                as_of=ctx.as_of,
                title=f"Bản tin rủi ro ký quỹ ngày {ctx.as_of.isoformat()}",
                source_kind=MemoSourceKind.GEMINI,
                sections=sections2,
                rendered_markdown=rendered2,
                citations=list(ctx.citations),
                allowed_numbers=allowed_numbers,
                guard_meta=MemoGuardMeta(
                    source="gemini",
                    guard_passed=True,
                    repaired=True,
                    rejected_numbers=[],
                    citation_errors=[],
                    missing_sections=[],
                    mode_used=ctx.mode_used,
                ),
                prompt_hash=ctx.prompt_hash,
                pre_fallback_guard_passed=True,
            )
        final_rej = val2.rejected_numbers or val1.rejected_numbers
        final_cit = val2.citation_errors or val1.citation_errors
        final_miss = val2.missing_sections or val1.missing_sections
    else:
        final_rej = val1.rejected_numbers
        final_cit = val1.citation_errors
        final_miss = val1.missing_sections

    return _fallback(
        source="deterministic_fallback_guard_rejected",
        rejected_numbers=final_rej,
        citation_errors=final_cit,
        missing_sections=final_miss,
        pre_fallback_passed=False,
    )


# ---------------------------------------------------------------------------
# Persistence payload (desk_publish_memo) shared by the API draft route and the EOD pipeline
# ---------------------------------------------------------------------------
def memo_publish_payload(
    draft: MemoDraft,
    *,
    run_id: Any,
    policy_id: Any,
    actor_role: str = "system",
    actor_id: Any | None = None,
    idempotency_key: Any | None = None,
    edit_note: str | None = None,
) -> dict[str, Any]:
    """JSON payload for ``public.desk_publish_memo`` built only from a validated ``MemoDraft``."""
    if not isinstance(draft, MemoDraft):
        raise TypeError("memo_publish_payload requires a validated MemoDraft")
    payload: dict[str, Any] = {
        "as_of": draft.as_of.isoformat(),
        "run_id": str(run_id),
        "policy_id": str(policy_id),
        "source_kind": _enum_str(draft.source_kind),
        "title": draft.title,
        "sections": [sec.model_dump(mode="json") for sec in draft.sections],
        "rendered_markdown": draft.rendered_markdown,
        "citations": [cit.model_dump(mode="json") for cit in draft.citations],
        "allowed_numbers": [str(n) for n in draft.allowed_numbers],
        "guard_meta": draft.guard_meta.model_dump(mode="json"),
        "prompt_hash": draft.prompt_hash,
        "actor_role": actor_role,
    }
    if actor_id is not None:
        payload["actor_id"] = str(actor_id)
    if idempotency_key is not None:
        payload["idempotency_key"] = str(idempotency_key)
    if edit_note:
        payload["edit_note"] = edit_note
    # Last line of defence: the persisted memo carries no account identifiers or keys.
    _walk_assert_no_pii(
        {k: v for k, v in payload.items() if k not in {"actor_id", "idempotency_key", "run_id", "policy_id"}},
        forbidden_ids=(),
    )
    return payload

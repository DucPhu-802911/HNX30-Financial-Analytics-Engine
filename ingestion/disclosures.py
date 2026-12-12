"""Disclosures, exchange trading status snapshots, and point-in-time financials crawler.

Sources (verified in docs/phase0/FEASIBILITY_REPORT.md):
  - HOSE Issuer News:  https://api.hsx.vn/n/api/v1/1/news/cate?aliasCate=tin-tuc/tin-to-chuc-niem-yet
  - HOSE Violations:   https://api.hsx.vn/n/api/v1/1/news/cate?aliasCate=tin-tuc/tin-tuc-vi-pham
  - HOSE Stock Status: https://api.hsx.vn/l/api/v1/1/securities/stock-status?statusListId={id}
  - SSI iBoard Status: https://iboard-query.ssi.com.vn/stock/exchange/{hose|hnx} (browser headers required)
  - Vietcap IQ Income: https://iq.vietcap.com.vn/api/iq-insight-service/v1/company/{TICKER}/financial-statement?section=INCOME_STATEMENT

Outputs:
  - `data/disclosure_events.csv`:
      event_date, ticker, exchange, event_type, detail, source_url, fetched_at
  - `data/financials_pit.csv`:
      ticker, period, public_date, revenue, net_income, net_income_parent, source_url, fetched_at
  - `data/status_snapshots/YYYY-MM-DD.json` (daily SSI adminStatus archive, written only when changed)
  - `data/disclosures_audit.json` (row counts, financials coverage, failures)

Constraints:
  - Strict <= 1.0 req/s per host with exponential backoff retries.
  - Zero look-ahead: financials are strictly keyed by `public_date`; events by `event_date`.
  - Resume-safe raw cache under `data/bronze_disclosures/` (gitignored).

CLI:
  python -m ingestion.disclosures --resume
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Sequence
import unicodedata
from urllib.parse import urlsplit

import pandas as pd
import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger(__name__)

DEFAULT_BRONZE_DIR = _REPO_ROOT / "data" / "bronze_disclosures"
DEFAULT_EVENTS_PATH = _REPO_ROOT / "data" / "disclosure_events.csv"
DEFAULT_FINANCIALS_PATH = _REPO_ROOT / "data" / "financials_pit.csv"
DEFAULT_SNAPSHOTS_DIR = _REPO_ROOT / "data" / "status_snapshots"
DEFAULT_AUDIT_PATH = _REPO_ROOT / "data" / "disclosures_audit.json"
DEFAULT_UNIVERSE_PATH = _REPO_ROOT / "docs" / "phase0" / "full_market_universe.csv"

HSX_NEWS_URL = "https://api.hsx.vn/n/api/v1/1/news/cate"
HSX_NEWS_ITEM_URL_TEMPLATE = "https://api.hsx.vn/n/api/v1/1/news/{news_id}"
HSX_STATUS_URL = "https://api.hsx.vn/l/api/v1/1/securities/stock-status"
SSI_EXCHANGE_URL_TEMPLATE = "https://iboard-query.ssi.com.vn/stock/exchange/{exchange}"
VIETCAP_INCOME_URL_TEMPLATE = (
    "https://iq.vietcap.com.vn/api/iq-insight-service/v1/company/"
    "{ticker}/financial-statement?section=INCOME_STATEMENT"
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

HSX_HEADERS: dict[str, str] = {
    "User-Agent": _BROWSER_UA,
    "Origin": "https://www.hsx.vn",
    "Referer": "https://www.hsx.vn/",
    "Accept": "application/json, text/plain, */*",
}

SSI_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": _BROWSER_UA,
    "Origin": "https://iboard.ssi.com.vn",
    "Referer": "https://iboard.ssi.com.vn/",
    "Accept": "application/json, text/plain, */*",
}

VIETCAP_HEADERS: dict[str, str] = {
    "User-Agent": _BROWSER_UA,
    "Origin": "https://trading.vietcap.com.vn",
    "Referer": "https://trading.vietcap.com.vn/",
    "Accept": "application/json, text/plain, */*",
}

DISCLOSURE_EVENT_COLUMNS: list[str] = [
    "event_date",
    "ticker",
    "exchange",
    "event_type",
    "detail",
    "source_url",
    "fetched_at",
]

FINANCIALS_PIT_COLUMNS: list[str] = [
    "ticker",
    "period",
    "public_date",
    "revenue",
    "net_income",
    "net_income_parent",
    "source_url",
    "fetched_at",
]

VALID_EVENT_TYPES: tuple[str, ...] = (
    "warning",
    "control",
    "restriction",
    "suspension",
    "audit_qualified",
    "audit_disclaimer",
    "audit_adverse",
    "late_filing",
    "loss_after_tax",
)

HSX_STATUS_MAP: dict[int, str] = {
    33: "warning",
    47: "warning",
    48: "warning",
    49: "warning",
    34: "control",
    50: "control",
    35: "suspension",
    36: "suspension",
    37: "suspension",
    53: "suspension",
    54: "suspension",
    38: "restriction",
    51: "restriction",
    52: "restriction",
    57: "restriction",
}

HSX_ISSUER_NEWS_QUERIES: tuple[tuple[str, str], ...] = (
    ("warning", "diện cảnh báo"),
    ("control", "diện kiểm soát"),
    ("restriction", "hạn chế giao dịch"),
    ("suspension", "đình chỉ giao dịch"),
    ("audit_qualified_1", "ý kiến ngoại trừ"),
    ("audit_qualified_2", "kiểm toán ngoại trừ"),
    ("audit_disclaimer", "từ chối"),
    ("audit_adverse", "trái ngược"),
    ("late_filing", "chậm công bố"),
)

_TICKER_PREFIX_RE = re.compile(r"^\s*([A-Z][A-Z0-9]{2,7})\s*:")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PERIOD_RE = re.compile(r"^\d{4}(?:Q[1-4])?$")


class _HostPacer:
    """Enforces at most `max_rps` (hard-capped at 1.0 req/s) independently per host."""

    def __init__(
        self,
        max_rps: float = 1.0,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        effective_rps = min(max(float(max_rps), 0.1), 1.0)
        self.min_interval = 1.0 / effective_rps
        self._monotonic = monotonic
        self._sleep = sleep
        self._last_by_host: dict[str, float] = {}

    def wait(self, url: str) -> None:
        host = urlsplit(url).netloc.lower() or "default"
        now = self._monotonic()
        last = self._last_by_host.get(host)
        if last is not None:
            elapsed = now - last
            if elapsed < self.min_interval:
                self._sleep(self.min_interval - elapsed)
        self._last_by_host[host] = self._monotonic()


class PoliteHttpClient:
    """Polite HTTP client enforcing <= 1 req/s per host with exponential backoff retries."""

    def __init__(
        self,
        session: Any = None,
        *,
        max_rps: float = 1.0,
        timeout_s: float = 20.0,
        max_retries: int = 3,
        backoff_base_s: float = 1.5,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.session = session if session is not None else requests.Session()
        self.pacer = _HostPacer(max_rps=max_rps, monotonic=monotonic, sleep=sleep)
        self.timeout_s = float(timeout_s)
        self.max_retries = max(int(max_retries), 1)
        self.backoff_base_s = float(backoff_base_s)
        self._sleep = sleep
        self.warnings: list[str] = []

    def _warn(self, message: str) -> None:
        logger.warning(message)
        self.warnings.append(message)

    def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any | None:
        """Execute a rate-limited HTTP GET with retries on transient errors (429/5xx/network)."""
        for attempt in range(self.max_retries):
            self.pacer.wait(url)
            try:
                resp = self.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout_s,
                )
            except requests.RequestException as exc:
                if attempt == self.max_retries - 1:
                    self._warn(f"GET failed after {self.max_retries} attempts ({url}): {exc}")
                    return None
                self._sleep(self.backoff_base_s * (2 ** attempt))
                continue

            status = int(getattr(resp, "status_code", 0))
            if status == 200:
                return resp

            if status in (429, 500, 502, 503, 504):
                if attempt == self.max_retries - 1:
                    self._warn(f"GET returned HTTP {status} after retries ({url})")
                    return None
                self._sleep(self.backoff_base_s * (2 ** attempt))
                continue

            self._warn(f"GET returned HTTP {status} ({url})")
            return resp

        return None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_text(text: Any) -> str:
    if text is None:
        return ""
    s = unicodedata.normalize("NFC", str(text))
    return re.sub(r"\s+", " ", s).strip()


def _strip_html(text: Any) -> str:
    raw = str(text or "")
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    return _normalize_text(cleaned)


def _to_date(value: date | datetime | pd.Timestamp | str) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _ts_to_iso(ts: Any) -> str:
    if ts is None or ts == "":
        return ""
    try:
        val = int(float(ts))
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    # Handle millisecond timestamps if ever returned
    if val > 10_000_000_000:
        val //= 1000
    try:
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(num):
        return None
    return num


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def extract_ticker_from_title(title: str) -> str:
    """Extract leading exchange ticker prefix (e.g. 'TTF: ...' -> 'TTF')."""
    m = _TICKER_PREFIX_RE.match(_normalize_text(title))
    return m.group(1).upper() if m else ""


def classify_event_title(title: str, *, alias_cate: str = "") -> str | None:
    """Classify a Vietnamese corporate disclosure title into a canonical Phase 0 event_type.

    Returns one of `VALID_EVENT_TYPES` or `None` when the notice is not a distress disclosure
    (e.g. removal from warning status `"ra khỏi diện cảnh báo"`, or non-audit `"từ chối"`).
    """
    t = _normalize_text(title).lower()
    if not t:
        return None

    audit_ctx = any(k in t for k in ("kiểm toán", "soát xét", "bctc", "báo cáo tài chính"))

    # 1. Audit opinions (highest specificity when present)
    if "ý kiến trái ngược" in t or ("trái ngược" in t and audit_ctx):
        return "audit_adverse"
    if (
        "từ chối đưa ra" in t
        or "từ chối cho ý kiến" in t
        or ("từ chối" in t and audit_ctx)
    ):
        return "audit_disclaimer"
    if (
        "ý kiến ngoại trừ" in t
        or "kiểm toán ngoại trừ" in t
        or "ngoại trừ kiểm toán" in t
        or ("ngoại trừ" in t and audit_ctx)
    ):
        return "audit_qualified"

    # 2. Status transitions ("chuyển ... từ [X] sang [Y]") -> classify by destination status [Y]
    if "sang" in t and ("chuyển" in t or "từ diện" in t):
        target_part = t.split("sang", 1)[1]
        if "đình chỉ" in target_part:
            return "suspension"
        if "hạn chế giao dịch" in target_part:
            return "restriction"
        if "kiểm soát" in target_part:
            return "control"
        if "cảnh báo" in target_part:
            return "warning"

    # 3. Exclude status-removal notices ("ra khỏi diện...", "đưa ra khỏi diện...")
    is_status_removal = any(
        kw in t for kw in ("ra khỏi", "đưa ra khỏi", "rút khỏi", "thoát khỏi")
    )
    if not is_status_removal:
        if "đình chỉ giao dịch" in t or "diện đình chỉ" in t:
            return "suspension"
        if "hạn chế giao dịch" in t:
            return "restriction"
        if "diện kiểm soát" in t or "bị kiểm soát" in t or "chứng khoán kiểm soát" in t:
            return "control"
        if "diện cảnh báo" in t or "bị cảnh báo" in t or "chứng khoán cảnh báo" in t:
            return "warning"

    # 4. Late filing / disclosure violations
    if (
        any(
            kw in t
            for kw in (
                "chậm công bố",
                "chậm cbtt",
                "chậm nộp",
                "nhắc nhở công bố",
                "nhắc nhở chậm",
                "vi phạm công bố",
                "vi phạm cbtt",
                "xử phạt vi phạm",
            )
        )
        or alias_cate == "tin-tuc/tin-tuc-vi-pham"
    ):
        return "late_filing"

    # 5. Explicit loss-after-tax disclosure
    if any(
        kw in t
        for kw in (
            "lợi nhuận sau thuế âm",
            "lợi nhuận sau thuế là số âm",
            "lnst âm",
            "lỗ sau thuế",
            "npat=-",
        )
    ):
        return "loss_after_tax"

    return None


def events_known_at(
    events: pd.DataFrame,
    as_of: date,
    lookback_days: int,
) -> pd.DataFrame:
    """Return disclosure events strictly visible on `as_of` within `[as_of - lookback_days, as_of]`.

    Enforces zero look-ahead: rows with `event_date > as_of` or unparseable dates are never returned.
    """
    if int(lookback_days) < 0:
        raise ValueError(f"lookback_days must be >= 0, got {lookback_days}")

    if events is None or events.empty:
        cols = list(events.columns) if isinstance(events, pd.DataFrame) and len(events.columns) > 0 else DISCLOSURE_EVENT_COLUMNS
        return pd.DataFrame(columns=cols)

    as_of_date = _to_date(as_of)
    window_start = as_of_date - timedelta(days=int(lookback_days))

    parsed = pd.to_datetime(events["event_date"], errors="coerce")
    valid_mask = parsed.notna()
    if not valid_mask.any():
        return events.iloc[0:0].copy()

    ev_dates = parsed.loc[valid_mask].dt.date
    in_window = (ev_dates >= window_start) & (ev_dates <= as_of_date)
    keep_idx = ev_dates.index[in_window]
    return events.loc[keep_idx].copy().reset_index(drop=True)


def financials_known_at(
    financials: pd.DataFrame,
    as_of: date,
) -> pd.DataFrame:
    """Return financial statements strictly visible on `as_of` (`public_date <= as_of`).

    Enforces zero look-ahead: statements are invisible strictly before `public_date`
    regardless of when the fiscal `period` ended.
    """
    if financials is None or financials.empty:
        cols = (
            list(financials.columns)
            if isinstance(financials, pd.DataFrame) and len(financials.columns) > 0
            else FINANCIALS_PIT_COLUMNS
        )
        return pd.DataFrame(columns=cols)

    as_of_date = _to_date(as_of)
    parsed = pd.to_datetime(financials["public_date"], errors="coerce")
    valid_mask = parsed.notna()
    if not valid_mask.any():
        return financials.iloc[0:0].copy()

    pub_dates = parsed.loc[valid_mask].dt.date
    keep_idx = pub_dates.index[pub_dates <= as_of_date]
    return financials.loc[keep_idx].copy().reset_index(drop=True)


def normalize_events_df(df: pd.DataFrame | None) -> pd.DataFrame:
    """Validate and normalize disclosure events into canonical `DISCLOSURE_EVENT_COLUMNS`."""
    if df is None or df.empty:
        return pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)

    missing = [c for c in DISCLOSURE_EVENT_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required disclosure event columns: {missing}")

    out = df[DISCLOSURE_EVENT_COLUMNS].copy()
    for col in DISCLOSURE_EVENT_COLUMNS:
        out[col] = out[col].fillna("").astype(str).map(_normalize_text)

    out["ticker"] = out["ticker"].str.upper()
    out["exchange"] = out["exchange"].str.upper()
    out["event_type"] = out["event_type"].str.lower()

    out = out.loc[
        out["event_date"].str.match(_ISO_DATE_RE)
        & (out["ticker"] != "")
        & (out["source_url"] != "")
        & (out["fetched_at"] != "")
    ].copy()

    if out.empty:
        return pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)

    bad_types = set(out["event_type"]) - set(VALID_EVENT_TYPES)
    if bad_types:
        raise ValueError(f"Invalid disclosure event_type values: {sorted(bad_types)}")

    out = out.drop_duplicates(
        subset=["event_date", "ticker", "exchange", "event_type", "source_url", "detail"],
        keep="first",
    )
    out = out.sort_values(
        ["event_date", "ticker", "event_type", "source_url", "detail"],
        ascending=[False, True, True, True, True],
        kind="mergesort",
    ).reset_index(drop=True)
    return out


def normalize_financials_df(df: pd.DataFrame | None) -> pd.DataFrame:
    """Validate and normalize point-in-time financials into canonical `FINANCIALS_PIT_COLUMNS`."""
    if df is None or df.empty:
        return pd.DataFrame(columns=FINANCIALS_PIT_COLUMNS)

    missing = [c for c in FINANCIALS_PIT_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required financials columns: {missing}")

    out = df[FINANCIALS_PIT_COLUMNS].copy()
    for col in ("ticker", "period", "public_date", "source_url", "fetched_at"):
        out[col] = out[col].fillna("").astype(str).map(_normalize_text)
    out["ticker"] = out["ticker"].str.upper()
    out["period"] = out["period"].str.upper()

    for num_col in ("revenue", "net_income", "net_income_parent"):
        out[num_col] = pd.to_numeric(out[num_col], errors="coerce")

    out = out.loc[
        (out["ticker"] != "")
        & out["period"].str.match(_PERIOD_RE)
        & out["public_date"].str.match(_ISO_DATE_RE)
        & (out["source_url"] != "")
        & (out["fetched_at"] != "")
    ].copy()

    if out.empty:
        return pd.DataFrame(columns=FINANCIALS_PIT_COLUMNS)

    out = out.drop_duplicates(subset=["ticker", "period"], keep="last")
    out = out.sort_values(
        ["ticker", "period"],
        ascending=[True, True],
        kind="mergesort",
    ).reset_index(drop=True)
    return out


def parse_hsx_news_items(
    items: Sequence[dict[str, Any]],
    *,
    alias_cate: str = "",
    fetched_at: str | None = None,
) -> pd.DataFrame:
    """Parse raw `api.hsx.vn/n/api/v1/1/news/cate` list items into disclosure events."""
    ts_fetched = fetched_at or _utc_now_iso()
    rows: list[dict[str, str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = _normalize_text(it.get("title"))
        if not title:
            continue
        event_type = classify_event_title(title, alias_cate=alias_cate)
        if event_type is None:
            continue
        ticker = extract_ticker_from_title(title)
        if not ticker:
            continue
        ev_date = _ts_to_iso(it.get("postedDate") or it.get("publishFrom"))
        news_id = it.get("id")
        if not ev_date or news_id is None:
            continue
        rows.append(
            {
                "event_date": ev_date,
                "ticker": ticker,
                "exchange": "HOSE",
                "event_type": event_type,
                "detail": title,
                "source_url": HSX_NEWS_ITEM_URL_TEMPLATE.format(news_id=news_id),
                "fetched_at": ts_fetched,
            }
        )
    return normalize_events_df(pd.DataFrame(rows) if rows else None)


def parse_hsx_status_items(
    items: Sequence[dict[str, Any]],
    *,
    status_list_id: int,
    event_type: str,
    source_url: str,
    fetched_at: str | None = None,
) -> pd.DataFrame:
    """Parse raw `api.hsx.vn/l/api/v1/1/securities/stock-status` list items into disclosure events."""
    ts_fetched = fetched_at or _utc_now_iso()
    rows: list[dict[str, str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        ticker = _normalize_text(it.get("securitiesCode")).upper()
        if not ticker:
            continue
        ev_date = _ts_to_iso(it.get("appliedDate") or it.get("datePublish"))
        if not ev_date:
            continue
        reason = _strip_html(it.get("reason")) or f"HOSE stock-status statusListId={status_list_id}"
        rows.append(
            {
                "event_date": ev_date,
                "ticker": ticker,
                "exchange": "HOSE",
                "event_type": event_type,
                "detail": reason,
                "source_url": source_url,
                "fetched_at": ts_fetched,
            }
        )
    return normalize_events_df(pd.DataFrame(rows) if rows else None)


def _ssi_status_to_event_type(admin_status: str, trading_status: str) -> str | None:
    adm = admin_status.strip().upper()
    trd = trading_status.strip().upper()
    if trd == "S" or adm == "SUS":
        return "suspension"
    if adm in ("RES", "C&R") or trd == "RT":
        return "restriction"
    if adm == "CTR":
        return "control"
    if adm in ("WFR", "WID", "WOV", "WRN"):
        return "warning"
    return None


def parse_ssi_exchange_payload(
    payload: dict[str, Any] | list[dict[str, Any]],
    *,
    exchange: str,
    snapshot_date: date,
    source_url: str,
    fetched_at: str | None = None,
) -> tuple[pd.DataFrame, dict[str, dict[str, str]]]:
    """Parse an SSI iBoard exchange response into (non-normal events DataFrame, status map)."""
    ts_fetched = fetched_at or _utc_now_iso()
    snap_iso = _to_date(snapshot_date).isoformat()
    ex_upper = exchange.strip().upper()

    if isinstance(payload, dict):
        items = payload.get("data") or []
    elif isinstance(payload, list):
        items = payload
    else:
        items = []

    rows: list[dict[str, str]] = []
    statuses: dict[str, dict[str, str]] = {}

    for it in items:
        if not isinstance(it, dict):
            continue
        tk = _normalize_text(it.get("stockSymbol")).upper()
        if not tk:
            continue
        adm = _normalize_text(it.get("adminStatus")).upper()
        trd = _normalize_text(it.get("tradingStatus")).upper()
        stock_type = _normalize_text(it.get("stockType")).lower()
        statuses[tk] = {
            "exchange": ex_upper,
            "adminStatus": adm,
            "tradingStatus": trd,
            "stockType": stock_type,
        }
        etype = _ssi_status_to_event_type(adm, trd)
        if etype:
            rows.append(
                {
                    "event_date": snap_iso,
                    "ticker": tk,
                    "exchange": ex_upper,
                    "event_type": etype,
                    "detail": f"SSI iBoard snapshot: adminStatus={adm}, tradingStatus={trd}",
                    "source_url": source_url,
                    "fetched_at": ts_fetched,
                }
            )

    sorted_statuses = {k: statuses[k] for k in sorted(statuses)}
    return normalize_events_df(pd.DataFrame(rows) if rows else None), sorted_statuses


def _extract_vietcap_revenue(rec: dict[str, Any]) -> float | None:
    """Extract net revenue across corporate/securities (isa3), banks (isb38), insurance (isi64)."""
    for key in ("isa3", "isb38", "isi64", "isa1"):
        val = _to_float(rec.get(key))
        if val is not None and val != 0.0:
            return val
    for key in ("isa3", "isb38", "isi64", "isa1"):
        val = _to_float(rec.get(key))
        if val is not None:
            return val
    return None


def parse_vietcap_income_payload(
    payload: dict[str, Any] | None,
    *,
    ticker: str,
    exchange: str = "",
    source_url: str,
    fetched_at: str | None = None,
    min_year: int = 2018,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Parse Vietcap IQ `INCOME_STATEMENT` JSON into `(financials_pit_df, loss_events_df)`."""
    ts_fetched = fetched_at or _utc_now_iso()
    tk = ticker.strip().upper()
    ex = exchange.strip().upper()

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return (
            pd.DataFrame(columns=FINANCIALS_PIT_COLUMNS),
            pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS),
        )

    fin_rows: list[dict[str, Any]] = []
    loss_rows: list[dict[str, str]] = []

    def _handle_record(rec: dict[str, Any], period_str: str, detail_label: str) -> None:
        pub_raw = str(rec.get("publicDate") or rec.get("createDate") or "").strip()[:10]
        if not _ISO_DATE_RE.match(pub_raw):
            return
        revenue = _extract_vietcap_revenue(rec)
        net_income = _to_float(rec.get("isa20"))
        net_income_parent = _to_float(rec.get("isa22"))
        if net_income is None and net_income_parent is not None:
            net_income = net_income_parent
        if net_income_parent is None and net_income is not None:
            net_income_parent = net_income

        fin_rows.append(
            {
                "ticker": tk,
                "period": period_str,
                "public_date": pub_raw,
                "revenue": revenue,
                "net_income": net_income,
                "net_income_parent": net_income_parent,
                "source_url": source_url,
                "fetched_at": ts_fetched,
            }
        )

        npat_for_loss = net_income_parent if net_income_parent is not None else net_income
        if npat_for_loss is not None and npat_for_loss < 0.0:
            loss_rows.append(
                {
                    "event_date": pub_raw,
                    "ticker": tk,
                    "exchange": ex,
                    "event_type": "loss_after_tax",
                    "detail": (
                        f"Vietcap IQ {detail_label} "
                        f"NPAT={npat_for_loss / 1e9:.2f}B VND (publicDate={pub_raw})"
                    ),
                    "source_url": source_url,
                    "fetched_at": ts_fetched,
                }
            )

    for rec in data.get("quarters") or []:
        if not isinstance(rec, dict):
            continue
        yr = rec.get("yearReport")
        qtr = rec.get("lengthReport")
        try:
            yr_i = int(yr)
            qtr_i = int(qtr)
        except (TypeError, ValueError):
            continue
        if yr_i < int(min_year) or qtr_i not in (1, 2, 3, 4):
            continue
        period = f"{yr_i}Q{qtr_i}"
        _handle_record(rec, period, period)

    for rec in data.get("years") or []:
        if not isinstance(rec, dict):
            continue
        yr = rec.get("yearReport")
        try:
            yr_i = int(yr)
        except (TypeError, ValueError):
            continue
        if yr_i < int(min_year):
            continue
        period = f"{yr_i}"
        _handle_record(rec, period, f"FY{yr_i}")

    return (
        normalize_financials_df(pd.DataFrame(fin_rows) if fin_rows else None),
        normalize_events_df(pd.DataFrame(loss_rows) if loss_rows else None),
    )


def archive_ssi_status_snapshot(
    statuses: dict[str, dict[str, str]],
    *,
    snapshot_date: date,
    snapshots_dir: Path | str = DEFAULT_SNAPSHOTS_DIR,
    fetched_at: str | None = None,
) -> tuple[Path | None, bool]:
    """Write `data/status_snapshots/YYYY-MM-DD.json` ONLY when `statuses` changed vs latest snapshot."""
    snap_dir = Path(snapshots_dir)
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_iso = _to_date(snapshot_date).isoformat()
    target = snap_dir / f"{snap_iso}.json"
    normalized = {k: statuses[k] for k in sorted(statuses)}

    # Compare against the latest existing snapshot dated <= snapshot_date
    existing_files = sorted(
        p for p in snap_dir.glob("????-??-??.json") if p.name <= target.name
    )
    if existing_files:
        latest_path = existing_files[-1]
        try:
            prev_payload = json.loads(latest_path.read_text(encoding="utf-8"))
            prev_statuses = prev_payload.get("statuses") if isinstance(prev_payload, dict) else None
        except (OSError, json.JSONDecodeError):
            prev_statuses = None
        if prev_statuses == normalized:
            return None, False

    payload = {
        "snapshot_date": snap_iso,
        "fetched_at": fetched_at or _utc_now_iso(),
        "ticker_count": len(normalized),
        "non_normal_count": sum(
            1
            for info in normalized.values()
            if _ssi_status_to_event_type(
                info.get("adminStatus", ""), info.get("tradingStatus", "")
            )
            is not None
        ),
        "statuses": normalized,
    }
    _atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2))
    return target, True


def fetch_ssi_status(
    client: PoliteHttpClient,
    *,
    snapshot_date: date | None = None,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    use_cache: bool = False,
    fetched_at: str | None = None,
) -> tuple[pd.DataFrame, dict[str, dict[str, str]], list[dict[str, Any]]]:
    """Fetch SSI iBoard HOSE + HNX adminStatus/tradingStatus using required browser headers."""
    snap_date = snapshot_date or date.today()
    ts_fetched = fetched_at or _utc_now_iso()
    b_dir = Path(bronze_dir) / "ssi"
    b_dir.mkdir(parents=True, exist_ok=True)

    frames: list[pd.DataFrame] = []
    combined_statuses: dict[str, dict[str, str]] = {}
    failures: list[dict[str, Any]] = []

    for ex_name, ep in (("HOSE", "hose"), ("HNX", "hnx")):
        url = SSI_EXCHANGE_URL_TEMPLATE.format(exchange=ep)
        cache_path = b_dir / f"ssi_{ep}_{snap_date.isoformat()}.json"
        payload: Any = None

        if use_cache and cache_path.exists():
            try:
                payload = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None

        if payload is None:
            resp = client.get(url, headers=dict(SSI_BROWSER_HEADERS))
            status_code = int(getattr(resp, "status_code", 0)) if resp is not None else 0
            if resp is None or status_code != 200:
                failures.append(
                    {
                        "source": "ssi_iboard",
                        "exchange": ex_name,
                        "url": url,
                        "http_status": status_code,
                        "reason": f"http_{status_code}" if status_code else "request_failed",
                    }
                )
                continue
            try:
                payload = resp.json()
            except ValueError as exc:
                failures.append(
                    {
                        "source": "ssi_iboard",
                        "exchange": ex_name,
                        "url": url,
                        "reason": f"json_error: {exc}",
                    }
                )
                continue
            _atomic_write_text(cache_path, json.dumps(payload, ensure_ascii=False))

        ev_df, st_map = parse_ssi_exchange_payload(
            payload,
            exchange=ex_name,
            snapshot_date=snap_date,
            source_url=url,
            fetched_at=ts_fetched,
        )
        if not ev_df.empty:
            frames.append(ev_df)
        combined_statuses.update(st_map)

    events = (
        normalize_events_df(pd.concat(frames, ignore_index=True))
        if frames
        else pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)
    )
    sorted_statuses = {k: combined_statuses[k] for k in sorted(combined_statuses)}
    return events, sorted_statuses, failures


def fetch_hsx_stock_status(
    client: PoliteHttpClient,
    *,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    use_cache: bool = False,
    fetched_at: str | None = None,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Fetch HOSE active special-monitoring stocks across all statusListIds."""
    ts_fetched = fetched_at or _utc_now_iso()
    b_dir = Path(bronze_dir) / "hsx_status"
    b_dir.mkdir(parents=True, exist_ok=True)

    frames: list[pd.DataFrame] = []
    failures: list[dict[str, Any]] = []

    for sid, etype in HSX_STATUS_MAP.items():
        cache_path = b_dir / f"status_{sid}.json"
        source_url = f"{HSX_STATUS_URL}?pageIndex=1&pageSize=200&statusListId={sid}"
        payload: Any = None

        if use_cache and cache_path.exists():
            try:
                payload = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None

        if payload is None:
            resp = client.get(
                HSX_STATUS_URL,
                params={"pageIndex": 1, "pageSize": 200, "statusListId": sid},
                headers=dict(HSX_HEADERS),
            )
            status_code = int(getattr(resp, "status_code", 0)) if resp is not None else 0
            if resp is None or status_code != 200:
                failures.append(
                    {
                        "source": "hsx_stock_status",
                        "status_list_id": sid,
                        "url": source_url,
                        "http_status": status_code,
                        "reason": f"http_{status_code}" if status_code else "request_failed",
                    }
                )
                continue
            try:
                payload = resp.json()
            except ValueError as exc:
                failures.append(
                    {
                        "source": "hsx_stock_status",
                        "status_list_id": sid,
                        "url": source_url,
                        "reason": f"json_error: {exc}",
                    }
                )
                continue
            _atomic_write_text(cache_path, json.dumps(payload, ensure_ascii=False))

        items = ((payload.get("data") or {}).get("list") or []) if isinstance(payload, dict) else []
        df_sid = parse_hsx_status_items(
            items,
            status_list_id=sid,
            event_type=etype,
            source_url=source_url,
            fetched_at=ts_fetched,
        )
        if not df_sid.empty:
            frames.append(df_sid)

    out = (
        normalize_events_df(pd.concat(frames, ignore_index=True))
        if frames
        else pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)
    )
    return out, failures


def _fetch_hsx_news_query(
    client: PoliteHttpClient,
    *,
    slug: str,
    alias_cate: str,
    title_kw: str,
    since: date,
    until: date,
    bronze_dir: Path,
    use_cache: bool,
    page_size: int = 100,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    total_count = 0
    total_pages = 1
    page = 1

    while page <= total_pages:
        cache_path = bronze_dir / f"{slug}_{since.isoformat()}_{until.isoformat()}_p{page}.json"
        payload: Any = None
        if use_cache and cache_path.exists():
            try:
                payload = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None

        if payload is None:
            params: dict[str, Any] = {
                "pageIndex": page,
                "pageSize": page_size,
                "startDate": since.isoformat(),
                "endDate": until.isoformat(),
                "aliasCate": alias_cate,
            }
            if title_kw:
                params["title"] = title_kw
            resp = client.get(HSX_NEWS_URL, params=params, headers=dict(HSX_HEADERS))
            status_code = int(getattr(resp, "status_code", 0)) if resp is not None else 0
            if resp is None or status_code != 200:
                failures.append(
                    {
                        "source": "hsx_violations" if alias_cate == "tin-tuc/tin-tuc-vi-pham" else "hsx_issuer_news",
                        "slug": slug,
                        "page": page,
                        "http_status": status_code,
                        "reason": f"http_{status_code}" if status_code else "request_failed",
                    }
                )
                break
            try:
                payload = resp.json()
            except ValueError as exc:
                failures.append(
                    {
                        "source": "hsx_violations" if alias_cate == "tin-tuc/tin-tuc-vi-pham" else "hsx_issuer_news",
                        "slug": slug,
                        "page": page,
                        "reason": f"json_error: {exc}",
                    }
                )
                break
            _atomic_write_text(cache_path, json.dumps(payload, ensure_ascii=False))

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            break
        paging = data.get("paging") or {}
        total_count = int(paging.get("totalCount") or 0)
        total_pages = max(int(paging.get("totalPages") or 1), 1)
        page_items = data.get("list") or []
        if not page_items:
            break
        items.extend(page_items)
        page += 1

    meta = {
        "alias_cate": alias_cate,
        "title_kw": title_kw,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "total_count": total_count,
        "fetched_items": len(items),
    }
    return items, meta, failures


def fetch_hsx_news(
    client: PoliteHttpClient,
    *,
    issuer_since: date = date(2025, 5, 5),
    violations_since: date = date(2021, 12, 22),
    until: date | None = None,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    use_cache: bool = False,
    fetched_at: str | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any], list[dict[str, Any]]]:
    """Fetch HOSE issuer news (`issuer_since`+) and violations (`violations_since`+).

    Returns `(issuer_events_df, violation_events_df, query_meta, failures)`.
    """
    end_date = until or date.today()
    ts_fetched = fetched_at or _utc_now_iso()
    b_dir = Path(bronze_dir) / "hsx_news"
    b_dir.mkdir(parents=True, exist_ok=True)

    issuer_frames: list[pd.DataFrame] = []
    query_meta: dict[str, Any] = {}
    failures: list[dict[str, Any]] = []

    for slug, kw in HSX_ISSUER_NEWS_QUERIES:
        items, meta, q_fail = _fetch_hsx_news_query(
            client,
            slug=f"issuer_{slug}",
            alias_cate="tin-tuc/tin-to-chuc-niem-yet",
            title_kw=kw,
            since=issuer_since,
            until=end_date,
            bronze_dir=b_dir,
            use_cache=use_cache,
        )
        query_meta[f"issuer_{slug}"] = meta
        failures.extend(q_fail)
        df_q = parse_hsx_news_items(
            items,
            alias_cate="tin-tuc/tin-to-chuc-niem-yet",
            fetched_at=ts_fetched,
        )
        if not df_q.empty:
            issuer_frames.append(df_q)

    viol_items, viol_meta, viol_fail = _fetch_hsx_news_query(
        client,
        slug="violations_all",
        alias_cate="tin-tuc/tin-tuc-vi-pham",
        title_kw="",
        since=violations_since,
        until=end_date,
        bronze_dir=b_dir,
        use_cache=use_cache,
    )
    query_meta["violations_all"] = viol_meta
    failures.extend(viol_fail)

    issuer_df = (
        normalize_events_df(pd.concat(issuer_frames, ignore_index=True))
        if issuer_frames
        else pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)
    )
    viol_df = parse_hsx_news_items(
        viol_items,
        alias_cate="tin-tuc/tin-tuc-vi-pham",
        fetched_at=ts_fetched,
    )
    return issuer_df, viol_df, query_meta, failures


def fetch_vietcap_financials(
    client: PoliteHttpClient,
    tickers_with_exchange: Sequence[tuple[str, str]],
    *,
    min_year: int = 2018,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    use_cache: bool = True,
    fetched_at: str | None = None,
    progress_every: int = 50,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any], list[dict[str, Any]]]:
    """Fetch Vietcap IQ `INCOME_STATEMENT` for all tickers (resume-safe per-ticker cache).

    Returns `(financials_pit_df, loss_events_df, stats_dict, failures_list)`.
    """
    ts_fetched = fetched_at or _utc_now_iso()
    vc_dir = Path(bronze_dir) / "vietcap_income"
    vc_dir.mkdir(parents=True, exist_ok=True)

    fin_frames: list[pd.DataFrame] = []
    loss_frames: list[pd.DataFrame] = []
    failures: list[dict[str, Any]] = []

    cached_hits = 0
    fetched_live = 0
    tickers_with_statements = 0
    tickers_no_data = 0

    total = len(tickers_with_exchange)
    for idx, (raw_tk, raw_ex) in enumerate(tickers_with_exchange, 1):
        tk = str(raw_tk).strip().upper()
        ex = str(raw_ex).strip().upper()
        if not tk:
            continue

        url = VIETCAP_INCOME_URL_TEMPLATE.format(ticker=tk)
        cache_path = vc_dir / f"{tk}.json"
        payload: Any = None

        if use_cache and cache_path.exists():
            try:
                payload = json.loads(cache_path.read_text(encoding="utf-8"))
                cached_hits += 1
            except (OSError, json.JSONDecodeError):
                payload = None

        if payload is None:
            resp = client.get(url, headers=dict(VIETCAP_HEADERS))
            status_code = int(getattr(resp, "status_code", 0)) if resp is not None else 0
            if resp is None or status_code != 200:
                failures.append(
                    {
                        "source": "vietcap_iq",
                        "ticker": tk,
                        "exchange": ex,
                        "url": url,
                        "http_status": status_code,
                        "reason": f"http_{status_code}" if status_code else "request_failed",
                    }
                )
                continue
            try:
                payload = resp.json()
            except ValueError as exc:
                failures.append(
                    {
                        "source": "vietcap_iq",
                        "ticker": tk,
                        "exchange": ex,
                        "url": url,
                        "reason": f"json_error: {exc}",
                    }
                )
                continue
            # Atomic write ensures resume-safety on interruption
            _atomic_write_text(cache_path, json.dumps(payload, ensure_ascii=False))
            fetched_live += 1

        fin_df, loss_df = parse_vietcap_income_payload(
            payload,
            ticker=tk,
            exchange=ex,
            source_url=url,
            fetched_at=ts_fetched,
            min_year=min_year,
        )
        if fin_df.empty:
            tickers_no_data += 1
            failures.append(
                {
                    "source": "vietcap_iq",
                    "ticker": tk,
                    "exchange": ex,
                    "url": url,
                    "reason": "no_statements_in_range",
                }
            )
        else:
            tickers_with_statements += 1
            fin_frames.append(fin_df)
            if not loss_df.empty:
                loss_frames.append(loss_df)

        if progress_every > 0 and (idx % progress_every == 0 or idx == total):
            logger.info(
                "Vietcap IQ progress: %d/%d (with_statements=%d, live=%d, cached=%d, failures=%d)",
                idx,
                total,
                tickers_with_statements,
                fetched_live,
                cached_hits,
                len(failures),
            )

    all_fin = (
        normalize_financials_df(pd.concat(fin_frames, ignore_index=True))
        if fin_frames
        else pd.DataFrame(columns=FINANCIALS_PIT_COLUMNS)
    )
    all_loss = (
        normalize_events_df(pd.concat(loss_frames, ignore_index=True))
        if loss_frames
        else pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)
    )

    q_periods = sorted(p for p in all_fin["period"].unique() if "Q" in p) if not all_fin.empty else []
    y_periods = sorted(p for p in all_fin["period"].unique() if "Q" not in p) if not all_fin.empty else []

    stats = {
        "tickers_requested": total,
        "tickers_with_statements": tickers_with_statements,
        "tickers_no_data": tickers_no_data,
        "cached_hits": cached_hits,
        "fetched_live": fetched_live,
        "total_statement_rows": int(len(all_fin)),
        "quarterly_rows": int(all_fin["period"].str.contains("Q").sum()) if not all_fin.empty else 0,
        "annual_rows": int((~all_fin["period"].str.contains("Q")).sum()) if not all_fin.empty else 0,
        "min_quarter": q_periods[0] if q_periods else "",
        "max_quarter": q_periods[-1] if q_periods else "",
        "min_year": y_periods[0] if y_periods else "",
        "max_year": y_periods[-1] if y_periods else "",
        "loss_event_rows": int(len(all_loss)),
    }
    return all_fin, all_loss, stats, failures


def load_universe_tickers(universe_path: Path | str = DEFAULT_UNIVERSE_PATH) -> list[tuple[str, str]]:
    """Load `(ticker, exchange)` pairs from `docs/phase0/full_market_universe.csv`."""
    df = pd.read_csv(universe_path, dtype=str).fillna("")
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for _, row in df.iterrows():
        tk = str(row.get("ticker", "")).strip().upper()
        ex = str(row.get("exchange", "")).strip().upper()
        if tk and tk not in seen:
            seen.add(tk)
            pairs.append((tk, ex))
    return pairs


def _source_from_url(url: str) -> str:
    if "iq.vietcap.com.vn" in url:
        return "vietcap_iq"
    if "iboard-query.ssi.com.vn" in url:
        return "ssi_iboard"
    if "securities/stock-status" in url:
        return "hsx_stock_status"
    if "api.hsx.vn/n/api/v1/1/news/" in url:
        return "hsx_news"
    return "other"


def _display_path(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.resolve().relative_to(_REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _merge_events_preserving_fetched_at(
    existing: pd.DataFrame,
    incoming: pd.DataFrame,
) -> pd.DataFrame:
    """Merge incoming disclosure events onto existing rows without churning fetched_at on unchanged keys."""
    if existing.empty:
        return normalize_events_df(incoming)
    if incoming.empty:
        return normalize_events_df(existing)
    # Keep existing rows first so normalize_events_df's drop_duplicates(keep="first") preserves fetched_at
    combined = pd.concat([existing[DISCLOSURE_EVENT_COLUMNS], incoming[DISCLOSURE_EVENT_COLUMNS]], ignore_index=True)
    return normalize_events_df(combined)


def _merge_financials_preserving_fetched_at(
    existing: pd.DataFrame,
    incoming: pd.DataFrame,
) -> pd.DataFrame:
    """Merge incoming PIT financials onto existing rows, preserving fetched_at when values are unchanged."""
    if existing.empty:
        return normalize_financials_df(incoming)
    if incoming.empty:
        return normalize_financials_df(existing)
    ext = normalize_financials_df(existing).set_index(["ticker", "period"])
    inc = normalize_financials_df(incoming).set_index(["ticker", "period"])
    shared = inc.index.intersection(ext.index)
    if len(shared) > 0:
        same = ext.loc[shared, "public_date"] == inc.loc[shared, "public_date"]
        for col in ("revenue", "net_income", "net_income_parent"):
            a = pd.to_numeric(ext.loc[shared, col], errors="coerce")
            b = pd.to_numeric(inc.loc[shared, col], errors="coerce")
            same &= (a.isna() & b.isna()) | ((a - b).abs() <= 1e-6)
        unchanged_idx = shared[same]
        if len(unchanged_idx) > 0:
            inc.loc[unchanged_idx, "fetched_at"] = ext.loc[unchanged_idx, "fetched_at"]
    combined = pd.concat([ext.reset_index(), inc.reset_index()], ignore_index=True)
    return normalize_financials_df(combined)


def run_disclosures_pipeline(
    *,
    issuer_since: date = date(2025, 5, 5),
    violations_since: date = date(2021, 12, 22),
    until: date | None = None,
    min_year: int = 2018,
    universe_path: Path | str = DEFAULT_UNIVERSE_PATH,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    events_out: Path | str = DEFAULT_EVENTS_PATH,
    financials_out: Path | str = DEFAULT_FINANCIALS_PATH,
    snapshots_dir: Path | str = DEFAULT_SNAPSHOTS_DIR,
    audit_out: Path | str = DEFAULT_AUDIT_PATH,
    use_cache: bool = True,
    max_rps: float = 1.0,
    daily: bool = False,
    lookback_days: int = 14,
    include_financials: bool = True,
    session: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run full or daily incremental disclosures + SSI status + optional Vietcap IQ PIT financials."""
    end_date = until or date.today()
    fetched_at = _utc_now_iso()
    b_dir = Path(bronze_dir)
    b_dir.mkdir(parents=True, exist_ok=True)

    eff_issuer_since = (end_date - timedelta(days=max(1, int(lookback_days)))) if daily else issuer_since
    eff_viol_since = (end_date - timedelta(days=max(1, int(lookback_days)))) if daily else violations_since
    eff_use_cache = False if daily else use_cache

    client = PoliteHttpClient(
        session=session,
        max_rps=max_rps,
        sleep=sleep,
        monotonic=monotonic,
    )

    logger.info(
        "1/4 Fetching HOSE issuer news (>=%s) and violations (>=%s)...",
        eff_issuer_since,
        eff_viol_since,
    )
    hsx_issuer_df, hsx_viol_df, hsx_news_meta, hsx_news_failures = fetch_hsx_news(
        client,
        issuer_since=eff_issuer_since,
        violations_since=eff_viol_since,
        until=end_date,
        bronze_dir=b_dir,
        use_cache=eff_use_cache,
        fetched_at=fetched_at,
    )

    logger.info("2/4 Fetching HOSE active stock-status...")
    hsx_status_df, hsx_status_failures = fetch_hsx_stock_status(
        client,
        bronze_dir=b_dir,
        use_cache=eff_use_cache,
        fetched_at=fetched_at,
    )

    logger.info("3/4 Fetching SSI iBoard status snapshot (HOSE + HNX)...")
    ssi_events_df, ssi_statuses, ssi_failures = fetch_ssi_status(
        client,
        snapshot_date=end_date,
        bronze_dir=b_dir,
        use_cache=eff_use_cache,
        fetched_at=fetched_at,
    )
    snapshot_path, snapshot_changed = (None, False)
    if ssi_statuses:
        snapshot_path, snapshot_changed = archive_ssi_status_snapshot(
            ssi_statuses,
            snapshot_date=end_date,
            snapshots_dir=snapshots_dir,
            fetched_at=fetched_at,
        )

    audit_path = Path(audit_out)
    prev_audit: dict[str, Any] = {}
    if audit_path.exists():
        try:
            loaded = json.loads(audit_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev_audit = loaded
        except json.JSONDecodeError:
            prev_audit = {}

    fin_path = Path(financials_out)
    if include_financials:
        tickers = load_universe_tickers(universe_path)
        logger.info("4/4 Fetching Vietcap IQ INCOME_STATEMENT (%d+) for %d tickers...", min_year, len(tickers))
        fin_df, vc_loss_df, vc_stats, vc_failures = fetch_vietcap_financials(
            client,
            tickers,
            min_year=min_year,
            bronze_dir=b_dir,
            use_cache=eff_use_cache,
            fetched_at=fetched_at,
        )
        if daily and fin_path.exists():
            existing_fin = pd.read_csv(fin_path, dtype=str)
            fin_df = _merge_financials_preserving_fetched_at(existing_fin, fin_df)
        fin_path.parent.mkdir(parents=True, exist_ok=True)
        fin_df.to_csv(fin_path, index=False)
    else:
        logger.info("4/4 Skipping Vietcap IQ financials crawl (--daily without --include-financials).")
        vc_loss_df = pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)
        vc_stats = dict(prev_audit.get("financials_coverage") or {})
        vc_failures = []

    # Combine all event sources into canonical disclosure_events.csv
    event_parts = [
        df
        for df in (hsx_issuer_df, hsx_viol_df, hsx_status_df, ssi_events_df, vc_loss_df)
        if not df.empty
    ]
    new_events_df = (
        normalize_events_df(pd.concat(event_parts, ignore_index=True))
        if event_parts
        else pd.DataFrame(columns=DISCLOSURE_EVENT_COLUMNS)
    )

    events_path = Path(events_out)
    if daily and events_path.exists():
        existing_events = pd.read_csv(events_path, dtype=str)
        all_events_df = _merge_events_preserving_fetched_at(existing_events, new_events_df)
    else:
        all_events_df = new_events_df

    events_path.parent.mkdir(parents=True, exist_ok=True)
    all_events_df.to_csv(events_path, index=False)

    # Track per-source counts (both pre-dedup per feed and final CSV by source URL host)
    rows_by_feed = {
        "hsx_issuer_news": int(len(hsx_issuer_df)),
        "hsx_violations": int(len(hsx_viol_df)),
        "hsx_stock_status": int(len(hsx_status_df)),
        "ssi_iboard": int(len(ssi_events_df)),
        "vietcap_iq": int(len(vc_loss_df)),
    }
    rows_by_source_final: dict[str, int] = {}
    if not all_events_df.empty:
        # Distinguish hsx_issuer_news vs hsx_violations by matching source_url membership
        viol_urls = set(hsx_viol_df["source_url"]) if not hsx_viol_df.empty else set()
        issuer_urls = set(hsx_issuer_df["source_url"]) if not hsx_issuer_df.empty else set()
        for url in all_events_df["source_url"]:
            src = _source_from_url(url)
            if src == "hsx_news":
                if url in viol_urls and url not in issuer_urls:
                    src = "hsx_violations"
                else:
                    src = "hsx_issuer_news"
            rows_by_source_final[src] = rows_by_source_final.get(src, 0) + 1

    rows_by_event_type = (
        {k: int(v) for k, v in all_events_df["event_type"].value_counts().sort_index().items()}
        if not all_events_df.empty
        else {}
    )

    all_failures = hsx_news_failures + hsx_status_failures + ssi_failures + vc_failures

    audit: dict[str, Any] = {
        "generated_at_utc": fetched_at,
        "mode": "daily" if daily else "full",
        "issuer_since": eff_issuer_since.isoformat(),
        "violations_since": eff_viol_since.isoformat(),
        "until": end_date.isoformat(),
        "min_year": int(min_year),
        "disclosure_events_total": int(len(all_events_df)),
        "disclosure_events_unique_tickers": int(all_events_df["ticker"].nunique()) if not all_events_df.empty else 0,
        "rows_by_event_type": rows_by_event_type,
        "rows_by_source": rows_by_source_final,
        "rows_by_feed_raw": rows_by_feed,
        "hsx_news_query_meta": hsx_news_meta,
        "ssi_snapshot": {
            "snapshot_date": end_date.isoformat(),
            "tickers_captured": len(ssi_statuses),
            "written": snapshot_changed,
            "path": _display_path(snapshot_path),
            "latest_snapshot": _display_path(
                max(Path(snapshots_dir).glob("*.json"), default=None)
                if Path(snapshots_dir).exists()
                else None
            ),
        },
        "financials_coverage": vc_stats,
        "failures_count": len(all_failures),
        "failures": all_failures,
        "warnings": client.warnings,
    }

    _atomic_write_text(audit_path, json.dumps(audit, ensure_ascii=False, indent=2))
    return audit


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(
        description="Crawl HOSE disclosures, SSI status snapshots, and Vietcap IQ PIT financials."
    )
    parser.add_argument(
        "--daily",
        action="store_true",
        help="Daily incremental update (recent HOSE news/status + SSI snapshot, merges into existing CSVs, skips Vietcap unless --include-financials)",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=14,
        help="Trailing calendar days for HOSE news/violations in --daily mode (default: 14)",
    )
    parser.add_argument(
        "--include-financials",
        action="store_true",
        help="Also refresh Vietcap IQ PIT financials in --daily mode (for weekly sweeps)",
    )
    parser.add_argument("--issuer-since", default="2025-05-05", help="HOSE issuer news start date YYYY-MM-DD")
    parser.add_argument("--violations-since", default="2021-12-22", help="HOSE violations start date YYYY-MM-DD")
    parser.add_argument("--until", default=None, help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--min-year", type=int, default=2018, help="Min Vietcap IQ report year (default: 2018)")
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE_PATH), help="Universe CSV path")
    parser.add_argument("--bronze-dir", default=str(DEFAULT_BRONZE_DIR), help="Resume-safe cache directory")
    parser.add_argument("--events-out", default=str(DEFAULT_EVENTS_PATH), help="Output disclosure events CSV")
    parser.add_argument("--financials-out", default=str(DEFAULT_FINANCIALS_PATH), help="Output PIT financials CSV")
    parser.add_argument("--snapshots-dir", default=str(DEFAULT_SNAPSHOTS_DIR), help="SSI status snapshots directory")
    parser.add_argument("--audit-out", default=str(DEFAULT_AUDIT_PATH), help="Output audit JSON path")
    parser.add_argument("--max-rps", type=float, default=1.0, help="Max requests/sec per host (<= 1.0)")
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Ignore cached bronze files and force fresh HTTP requests",
    )
    args = parser.parse_args(argv)

    include_fin = args.include_financials if args.daily else True
    audit = run_disclosures_pipeline(
        issuer_since=date.fromisoformat(args.issuer_since),
        violations_since=date.fromisoformat(args.violations_since),
        until=date.fromisoformat(args.until) if args.until else None,
        min_year=args.min_year,
        universe_path=Path(args.universe),
        bronze_dir=Path(args.bronze_dir),
        events_out=Path(args.events_out),
        financials_out=Path(args.financials_out),
        snapshots_dir=Path(args.snapshots_dir),
        audit_out=Path(args.audit_out),
        use_cache=not args.no_cache,
        max_rps=args.max_rps,
        daily=args.daily,
        lookback_days=args.lookback_days,
        include_financials=include_fin,
    )

    summary = {
        "disclosure_events_total": audit["disclosure_events_total"],
        "rows_by_event_type": audit["rows_by_event_type"],
        "rows_by_source": audit["rows_by_source"],
        "ssi_snapshot": audit["ssi_snapshot"],
        "financials_coverage": audit["financials_coverage"],
        "failures_count": audit["failures_count"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

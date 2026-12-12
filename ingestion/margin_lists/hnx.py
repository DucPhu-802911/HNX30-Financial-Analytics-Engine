"""HNX official non-marginable securities lists crawler (2018Q1 -> today).

Verified endpoints (docs/phase0/FEASIBILITY_REPORT.md):
  - Cookie bootstrap: https://hnx.vn/co-phieu-etfs/chung-khoan-ny-khong-ky-quy.html
  - Notice index:     https://hnx.vn/ModuleReportStockETFs/Report_Stock_ETFs_ListStocks/SearchForTinCKKKQ_Listed
  - Attachments:      https://hnx.vn/ModuleArticles/ArticlesCPEtfs/ArticlesFileAttach
  - Files:            https://owa.hnx.vn/ftp//PORTALNEW/HEADER_IMAGES/... (.xlsx / legacy .xls)

Constraints & review focus:
  - Strict <= 1.0 req/s per host with exponential backoff retries.
  - Raw responses cached under `data/bronze_margin_lists/hnx/` (gitignored).
  - Review Focus 2: `list_type` classified by content via `classify_notice`.
  - Review Focus 3: Refresh HNX session cookie once on 401/403, then fail soft with a warning.

CLI:
  python -m ingestion.margin_lists.hnx --since 2018-01-01
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable
import unicodedata
from urllib.parse import quote, urlsplit, urlunsplit
import warnings

from bs4 import BeautifulSoup
import openpyxl
import pandas as pd
import requests
import xlrd

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ingestion.margin_lists.store import (  # noqa: E402
    DEFAULT_LISTS_PATH,
    MARGIN_LIST_COLUMNS,
    classify_notice,
    classify_reason,
    load_data_sources_config,
    load_lists,
    normalize_lists_df,
    save_lists,
)

logger = logging.getLogger(__name__)

HNX_LANDING_URL = "https://hnx.vn/co-phieu-etfs/chung-khoan-ny-khong-ky-quy.html"
HNX_INDEX_URL = (
    "https://hnx.vn/ModuleReportStockETFs/Report_Stock_ETFs_ListStocks/SearchForTinCKKKQ_Listed"
)
HNX_ATTACH_URL = "https://hnx.vn/ModuleArticles/ArticlesCPEtfs/ArticlesFileAttach"

DEFAULT_BRONZE_DIR = _REPO_ROOT / "data" / "bronze_margin_lists" / "hnx"
DEFAULT_AUDIT_PATH = _REPO_ROOT / "data" / "margin_lists_audit.json"

DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://hnx.vn/vi-vn/co-phieu-etfs/chung-khoan-ny-khong-ky-quy.html",
}

_NOISE_TICKERS = frozenset({"MCK", "STT", "TT", "HNX", "HOSE", "UPCOM"})
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{2,7}$")


@dataclass(frozen=True)
class HnxNotice:
    article_id: int
    announce_date: str  # YYYY-MM-DD
    symbol: str
    title: str
    has_attachment: bool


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


class HnxHttpClient:
    """Polite HTTP client for HNX with single cookie-refresh retry on 401/403 (Review Focus 3)."""

    def __init__(
        self,
        session: Any = None,
        *,
        max_rps: float = 1.0,
        timeout_s: float = 25.0,
        max_retries: int = 3,
        backoff_base_s: float = 1.5,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.session = session if session is not None else requests.Session()
        if hasattr(self.session, "headers") and isinstance(self.session.headers, dict):
            for k, v in DEFAULT_HEADERS.items():
                self.session.headers.setdefault(k, v)
        self.pacer = _HostPacer(max_rps=max_rps, monotonic=monotonic, sleep=sleep)
        self.timeout_s = float(timeout_s)
        self.max_retries = max(int(max_retries), 1)
        self.backoff_base_s = float(backoff_base_s)
        self._sleep = sleep
        self._bootstrapped = False
        self.warnings: list[str] = []

    def _warn(self, message: str) -> None:
        logger.warning(message)
        self.warnings.append(message)

    def refresh_cookie(self) -> bool:
        """Fetch the HNX landing page to obtain/refresh the session cookie."""
        self.pacer.wait(HNX_LANDING_URL)
        try:
            resp = self.session.get(HNX_LANDING_URL, timeout=self.timeout_s)
            self._bootstrapped = True
            if getattr(resp, "status_code", 0) == 200:
                return True
            self._warn(f"HNX cookie refresh returned HTTP {getattr(resp, 'status_code', 'unknown')}")
            return False
        except requests.RequestException as exc:
            self._warn(f"HNX cookie refresh failed: {type(exc).__name__}: {exc}")
            return False

    def request(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        require_cookie: bool = False,
    ) -> Any | None:
        """Execute a throttled HTTP request with cookie refresh once on 401/403 and backoff on 5xx/429."""
        if require_cookie and not self._bootstrapped:
            self.refresh_cookie()

        cookie_refreshed = False
        for attempt in range(self.max_retries):
            self.pacer.wait(url)
            try:
                if method.upper() == "POST":
                    resp = self.session.post(url, data=data, headers=headers, timeout=self.timeout_s)
                else:
                    resp = self.session.get(url, headers=headers, timeout=self.timeout_s)
            except requests.RequestException as exc:
                if attempt == self.max_retries - 1:
                    self._warn(f"HNX request failed after {self.max_retries} attempts ({url}): {exc}")
                    return None
                self._sleep(self.backoff_base_s * (2 ** attempt))
                continue

            status = int(getattr(resp, "status_code", 0))
            if status == 200:
                return resp

            if status in (401, 403):
                if not cookie_refreshed:
                    cookie_refreshed = True
                    self.refresh_cookie()
                    # Retry once immediately after refreshing session cookie
                    self.pacer.wait(url)
                    try:
                        if method.upper() == "POST":
                            retry_resp = self.session.post(
                                url, data=data, headers=headers, timeout=self.timeout_s
                            )
                        else:
                            retry_resp = self.session.get(url, headers=headers, timeout=self.timeout_s)
                    except requests.RequestException as exc:
                        self._warn(f"HNX retry after cookie refresh failed ({url}): {exc}")
                        return None
                    retry_status = int(getattr(retry_resp, "status_code", 0))
                    if retry_status == 200:
                        return retry_resp
                    self._warn(
                        f"HNX endpoint returned HTTP {retry_status} after cookie refresh; "
                        f"failing soft ({url})"
                    )
                    return None
                self._warn(f"HNX endpoint returned HTTP {status}; failing soft ({url})")
                return None

            if status in (429, 500, 502, 503, 504):
                if attempt == self.max_retries - 1:
                    self._warn(f"HNX endpoint returned HTTP {status} after retries ({url})")
                    return None
                self._sleep(self.backoff_base_s * (2 ** attempt))
                continue

            self._warn(f"HNX endpoint returned unexpected HTTP {status} ({url})")
            return None

        return None


def _encode_url(raw_url: str) -> str:
    parts = urlsplit(raw_url.strip())
    return urlunsplit(
        (parts.scheme, parts.netloc, quote(parts.path, safe="/%"), parts.query, parts.fragment)
    )


def _parse_dmy_date(raw: str) -> str:
    s = (raw or "").strip()
    m = re.search(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", s)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return ""
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).isoformat()
        except ValueError:
            return ""
    return ""


def _parse_excel_date(value: Any, *, datemode: int = 0) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 35000 <= value <= 65000:
            try:
                return xlrd.xldate_as_datetime(float(value), datemode).date().isoformat()
            except Exception:  # noqa: BLE001
                return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
        return ""
    s = str(value).strip()
    if not s:
        return ""
    parsed = _parse_dmy_date(s)
    if parsed:
        return parsed
    try:
        num = float(s)
        if 35000 <= num <= 65000:
            return (date(1899, 12, 30) + timedelta(days=int(num))).isoformat()
    except ValueError:
        pass
    return ""


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    return re.sub(r"\s+", " ", text).strip()


def parse_hnx_index_html(html: str) -> list[HnxNotice]:
    """Parse HNX `SearchForTinCKKKQ_Listed` HTML response into structured `HnxNotice` entries."""
    soup = BeautifulSoup(html or "", "html.parser")
    notices: list[HnxNotice] = []
    for tr in soup.select("table#_tableDatasArticle tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue
        row_html = str(tr)
        m_id = re.search(r"funcViewDetailArticlesByID\((\d+)", row_html)
        if not m_id:
            m_id = re.search(r"funcShowFileAttach\((\d+)", row_html)
        if not m_id:
            continue
        ann_date = _parse_dmy_date(tds[1].get_text(" ", strip=True))
        if not ann_date:
            continue
        symbol = _clean_text(tds[2].get_text(" ", strip=True)).upper()
        title = _clean_text(tds[3].get_text(" ", strip=True))
        has_attach = bool(re.search(r"funcShowFileAttach\(\d+", row_html))
        notices.append(
            HnxNotice(
                article_id=int(m_id.group(1)),
                announce_date=ann_date,
                symbol=symbol,
                title=title,
                has_attachment=has_attach,
            )
        )
    return notices


def parse_hnx_attach_html(html: str) -> list[str]:
    """Extract normalized attachment download URLs from `ArticlesFileAttach` HTML."""
    soup = BeautifulSoup(html or "", "html.parser")
    urls: list[str] = []
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href or href.lower().startswith("javascript:"):
            continue
        if href.startswith("/"):
            href = f"https://hnx.vn{href}"
        urls.append(_encode_url(href))
    return urls


def _read_excel_rows(path: Path) -> tuple[list[list[Any]], str, int]:
    """Read rows from a `.xlsx` (openpyxl) or legacy `.xls` (xlrd) file."""
    ext = path.suffix.lower()
    if ext == ".xls":
        wb = xlrd.open_workbook(str(path))
        sh = wb.sheet_by_index(0)
        rows = [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]
        return rows, "xls", wb.datemode

    if ext == ".xlsx":
        rows_out: list[list[Any]] = []
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")
            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            try:
                sh = wb.worksheets[0]
                consecutive_empty = 0
                for row in sh.iter_rows(values_only=True):
                    vals = list(row)
                    if all(v is None or str(v).strip() == "" for v in vals):
                        consecutive_empty += 1
                        # Guard against Excel files with 1M empty formatted trailing rows (e.g. 2018Q2)
                        if len(rows_out) > 10 and consecutive_empty >= 30:
                            break
                        continue
                    consecutive_empty = 0
                    rows_out.append(vals)
            finally:
                wb.close()
        return rows_out, "xlsx", 0

    raise ValueError(f"Unsupported Excel file extension for HNX parser: {path.name}")


def parse_hnx_excel(
    path: Path | str,
    *,
    announce_date: str,
    source_url: str,
    fetched_at: str | None = None,
    list_type: str = "full_list",
) -> pd.DataFrame:
    """Parse a real HNX `.xlsx` or `.xls` non-marginable list attachment into Task 1 schema."""
    file_path = Path(path)
    rows, parse_method, datemode = _read_excel_rows(file_path)
    fetched = fetched_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    tk_col: int | None = None
    eff_col: int | None = None
    rsn_col: int | None = None
    header_idx = -1

    for idx, row in enumerate(rows[:15]):
        norm_cells = [_clean_text(c).lower() for c in row]
        joined = " ".join(norm_cells)
        if (
            any(k in joined for k in ("mck", "mã ck", "mã chứng"))
            and any(k in joined for k in ("lý do", "ly do"))
        ):
            header_idx = idx
            for ci, cell in enumerate(norm_cells):
                if tk_col is None and any(k in cell for k in ("mck", "mã ck", "mã chứng")):
                    tk_col = ci
                elif eff_col is None and any(k in cell for k in ("hiệu lực", "ngày")):
                    eff_col = ci
                elif rsn_col is None and any(k in cell for k in ("lý do", "ly do")):
                    rsn_col = ci
            break

    if tk_col is None:
        tk_col = 1
    if eff_col is None:
        eff_col = 3
    if rsn_col is None:
        rsn_col = 4

    records: list[dict[str, str]] = []
    seen_tickers: set[str] = set()
    start_idx = header_idx + 1 if header_idx >= 0 else 0

    for row in rows[start_idx:]:
        if tk_col >= len(row):
            continue
        raw_tk = _clean_text(row[tk_col]).replace(" ", "").upper()
        if not raw_tk or raw_tk in _NOISE_TICKERS or not _TICKER_RE.fullmatch(raw_tk):
            continue
        if raw_tk in seen_tickers:
            continue

        rsn = _clean_text(row[rsn_col]) if rsn_col < len(row) else ""
        if not rsn and rsn_col + 1 < len(row):
            rsn = _clean_text(row[rsn_col + 1])
        if not rsn:
            # Skip trailing footer/signature rows without a reason
            continue

        eff = _parse_excel_date(row[eff_col], datemode=datemode) if eff_col < len(row) else ""
        seen_tickers.add(raw_tk)
        records.append(
            {
                "announce_date": announce_date,
                "effective_date": eff or announce_date,
                "exchange": "HNX",
                "ticker": raw_tk,
                "list_type": list_type,
                "reason_code": classify_reason(rsn),
                "reason_text": rsn,
                "source_url": source_url,
                "fetched_at": fetched,
                "parse_method": parse_method,
            }
        )

    if not records:
        return pd.DataFrame(columns=MARGIN_LIST_COLUMNS)
    return normalize_lists_df(pd.DataFrame(records))


def _quarter_of(iso_date: str) -> str:
    yr, mo = int(iso_date[:4]), int(iso_date[5:7])
    return f"{yr}Q{(mo - 1) // 3 + 1}"


def _expected_quarters(since: date, until: date) -> list[str]:
    start_q = (since.month - 1) // 3 + 1
    end_q = (until.month - 1) // 3 + 1
    out: list[str] = []
    for y in range(since.year, until.year + 1):
        q0 = start_q if y == since.year else 1
        q1 = end_q if y == until.year else 4
        for q in range(q0, q1 + 1):
            out.append(f"{y}Q{q}")
    return out


def fetch_hnx_lists(
    since: date,
    *,
    until: date | None = None,
    bronze_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    session: Any = None,
    use_cache: bool = False,
    audit_out: dict[str, Any] | None = None,
    initial_prev_full: set[str] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> pd.DataFrame:
    """Fetch and parse HNX official non-marginable lists from `since` through `until` (default today)."""
    end_date = until or date.today()
    cfg = load_data_sources_config(config_path)
    hnx_cfg = (cfg.get("margin_lists") or {}).get("hnx") or {}
    page_size = int(hnx_cfg.get("page_size", 50))

    b_dir = Path(bronze_dir) if bronze_dir is not None else DEFAULT_BRONZE_DIR
    b_dir.mkdir(parents=True, exist_ok=True)

    client = HnxHttpClient(
        session=session,
        max_rps=float(hnx_cfg.get("max_rps", 1.0)),
        timeout_s=float(hnx_cfg.get("timeout_s", 25.0)),
        max_retries=int(hnx_cfg.get("max_retries", 3)),
        backoff_base_s=float(hnx_cfg.get("backoff_base_s", 1.5)),
        monotonic=monotonic,
        sleep=sleep,
    )

    from_str = since.strftime("%d/%m/%Y")
    to_str = end_date.strftime("%d/%m/%Y")
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Paginate HNX index for exchange-level lists (pMaChungKhoan="HNX")
    all_notices: list[HnxNotice] = []
    seen_ids: set[int] = set()
    page = 1
    while True:
        idx_cache = b_dir / f"index_hnx_{since.isoformat()}_{end_date.isoformat()}_p{page}.html"
        if use_cache and idx_cache.exists():
            html = idx_cache.read_text(encoding="utf-8")
        else:
            resp = client.request(
                "POST",
                HNX_INDEX_URL,
                data={
                    "_pFromDate": from_str,
                    "_pToDate": to_str,
                    "pTieuDeTin": "",
                    "pMaChungKhoan": "HNX",
                    "pCurrentPage": page,
                    "pRecordOnPage": page_size,
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
                require_cookie=True,
            )
            if resp is None:
                break
            html = getattr(resp, "text", "") or ""
            idx_cache.write_text(html, encoding="utf-8")

        page_notices = parse_hnx_index_html(html)
        if not page_notices:
            break
        new_in_page = 0
        for n in page_notices:
            if n.article_id not in seen_ids:
                seen_ids.add(n.article_id)
                all_notices.append(n)
                new_in_page += 1
        if len(page_notices) < page_size or new_in_page == 0:
            break
        page += 1

    # Filter to HNX notices within [since, end_date] and process chronologically (oldest -> newest)
    filtered = [
        n
        for n in all_notices
        if n.symbol == "HNX"
        and n.has_attachment
        and since.isoformat() <= n.announce_date <= end_date.isoformat()
    ]
    filtered.sort(key=lambda n: (n.announce_date, n.article_id))

    frames: list[pd.DataFrame] = []
    prev_full: set[str] = {str(t).strip().upper() for t in initial_prev_full} if initial_prev_full else set()
    per_notice: list[dict[str, Any]] = []
    skipped_non_excel: list[dict[str, Any]] = []
    unparsed_notices: list[dict[str, Any]] = []

    for notice in filtered:
        quarter = _quarter_of(notice.announce_date)
        att_cache = b_dir / f"attach_{notice.article_id}.html"
        if use_cache and att_cache.exists():
            att_html = att_cache.read_text(encoding="utf-8")
        else:
            att_resp = client.request(
                "POST",
                HNX_ATTACH_URL,
                data={"pArticlesID": notice.article_id},
                headers={"X-Requested-With": "XMLHttpRequest"},
                require_cookie=True,
            )
            if att_resp is None:
                unparsed_notices.append(
                    {
                        "article_id": notice.article_id,
                        "quarter": quarter,
                        "announce_date": notice.announce_date,
                        "title": notice.title,
                        "reason": "attach_fetch_failed",
                    }
                )
                continue
            att_html = getattr(att_resp, "text", "") or ""
            att_cache.write_text(att_html, encoding="utf-8")

        urls = parse_hnx_attach_html(att_html)
        excel_urls = [u for u in urls if urlsplit(u).path.lower().endswith((".xlsx", ".xls"))]
        if not excel_urls:
            skipped_non_excel.append(
                {
                    "article_id": notice.article_id,
                    "quarter": quarter,
                    "announce_date": notice.announce_date,
                    "title": notice.title,
                    "attachment_urls": urls,
                    "reason": "non_excel_attachment",
                }
            )
            continue

        file_url = excel_urls[0]
        ext = ".xlsx" if urlsplit(file_url).path.lower().endswith(".xlsx") else ".xls"
        file_cache = b_dir / f"{quarter}_{notice.article_id}{ext}"

        if not (use_cache and file_cache.exists()):
            file_resp = client.request("GET", file_url, require_cookie=False)
            if file_resp is None or not getattr(file_resp, "content", b""):
                unparsed_notices.append(
                    {
                        "article_id": notice.article_id,
                        "quarter": quarter,
                        "announce_date": notice.announce_date,
                        "title": notice.title,
                        "source_url": file_url,
                        "reason": "file_download_failed",
                    }
                )
                continue
            file_cache.write_bytes(file_resp.content)

        try:
            df_notice = parse_hnx_excel(
                file_cache,
                announce_date=notice.announce_date,
                source_url=file_url,
                fetched_at=fetched_at,
                list_type="full_list",
            )
        except Exception as exc:  # noqa: BLE001 — fail soft on corrupt file
            client._warn(f"Failed to parse {file_cache.name} ({file_url}): {exc}")
            unparsed_notices.append(
                {
                    "article_id": notice.article_id,
                    "quarter": quarter,
                    "announce_date": notice.announce_date,
                    "title": notice.title,
                    "source_url": file_url,
                    "reason": f"parse_error: {type(exc).__name__}: {exc}",
                }
            )
            continue

        if df_notice.empty:
            unparsed_notices.append(
                {
                    "article_id": notice.article_id,
                    "quarter": quarter,
                    "announce_date": notice.announce_date,
                    "title": notice.title,
                    "source_url": file_url,
                    "reason": "zero_rows_parsed",
                }
            )
            continue

        # Review Focus 2: classify from content (overlap vs previous full list), not title
        tickers = df_notice["ticker"].tolist()
        list_type = classify_notice(
            tickers,
            prev_full,
            title=notice.title,
            config_path=config_path,
        )
        df_notice["list_type"] = list_type
        if list_type == "full_list":
            prev_full = set(tickers)

        frames.append(df_notice)
        per_notice.append(
            {
                "article_id": notice.article_id,
                "quarter": quarter,
                "announce_date": notice.announce_date,
                "title": notice.title,
                "list_type": list_type,
                "parse_method": str(df_notice["parse_method"].iloc[0]),
                "rows": int(len(df_notice)),
                "source_url": file_url,
            }
        )

    out = (
        normalize_lists_df(pd.concat(frames, ignore_index=True))
        if frames
        else pd.DataFrame(columns=MARGIN_LIST_COLUMNS)
    )

    if audit_out is not None:
        full_notices = [n for n in per_notice if n["list_type"] == "full_list"]
        full_quarters = sorted({n["quarter"] for n in full_notices})
        rows_per_quarter: dict[str, int] = {}
        parse_method_by_quarter: dict[str, str] = {}
        for n in full_notices:
            q = n["quarter"]
            rows_per_quarter[q] = rows_per_quarter.get(q, 0) + int(n["rows"])
            parse_method_by_quarter[q] = n["parse_method"]
        expected = _expected_quarters(since, end_date)
        missing_quarters = [q for q in expected if q not in rows_per_quarter]

        audit_out.clear()
        audit_out.update(
            {
                "generated_at_utc": fetched_at,
                "exchange": "HNX",
                "since": since.isoformat(),
                "until": end_date.isoformat(),
                "total_rows": int(len(out)),
                "unique_tickers": int(out["ticker"].nunique()) if not out.empty else 0,
                "full_list_quarters_count": len(full_quarters),
                "full_list_quarters": full_quarters,
                "rows_per_quarter": rows_per_quarter,
                "parse_method_by_quarter": parse_method_by_quarter,
                "missing_quarters": missing_quarters,
                "unparsed_notices": unparsed_notices,
                "skipped_non_excel": skipped_non_excel,
                "warnings": client.warnings,
                "per_notice": per_notice,
            }
        )

    return out


def _merge_hnx_incremental(existing_hnx: pd.DataFrame, incoming_hnx: pd.DataFrame) -> pd.DataFrame:
    """Merge newly fetched HNX rows into existing HNX history, preserving fetched_at on unchanged rows."""
    if incoming_hnx.empty:
        return existing_hnx
    if existing_hnx.empty:
        return incoming_hnx
    pk = ["announce_date", "exchange", "ticker", "list_type"]
    ext = normalize_lists_df(existing_hnx)
    inc = normalize_lists_df(incoming_hnx)
    # Keep existing rows first so drop_duplicates(keep='first') preserves existing fetched_at on unchanged keys
    merged = pd.concat([ext, inc], ignore_index=True)
    merged = merged.drop_duplicates(subset=pk, keep="first")
    return normalize_lists_df(merged)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Crawl HNX official non-marginable securities lists.")
    parser.add_argument("--since", default="2018-01-01", help="Start date YYYY-MM-DD (default: 2018-01-01)")
    parser.add_argument("--until", default=None, help="End date YYYY-MM-DD (default: today)")
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Check only recent HNX notices since last announce_date and merge without wiping history",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=90,
        help="Fallback lookback days for --incremental when no HNX history exists (default: 90)",
    )
    parser.add_argument("--output", default=str(DEFAULT_LISTS_PATH), help="Output canonical CSV path")
    parser.add_argument("--audit", default=str(DEFAULT_AUDIT_PATH), help="Output audit JSON path")
    parser.add_argument("--bronze-dir", default=str(DEFAULT_BRONZE_DIR), help="Raw cache directory")
    parser.add_argument("--use-cache", action="store_true", help="Reuse cached bronze files when available")
    args = parser.parse_args(argv)

    until_date = date.fromisoformat(args.until) if args.until else date.today()
    out_path = Path(args.output)
    existing = load_lists(out_path) if out_path.exists() else pd.DataFrame(columns=MARGIN_LIST_COLUMNS)
    other_ex = existing.loc[existing["exchange"] != "HNX"].copy()
    existing_hnx = existing.loc[existing["exchange"] == "HNX"].copy()

    initial_prev_full: set[str] | None = None
    if args.incremental:
        if not existing_hnx.empty:
            last_ann = date.fromisoformat(str(existing_hnx["announce_date"].max()))
            since_date = last_ann - timedelta(days=14)
            full_rows = existing_hnx.loc[existing_hnx["list_type"] == "full_list"]
            if not full_rows.empty:
                latest_full_dt = str(full_rows["announce_date"].max())
                initial_prev_full = set(
                    full_rows.loc[full_rows["announce_date"] == latest_full_dt, "ticker"].tolist()
                )
        else:
            since_date = until_date - timedelta(days=max(1, int(args.lookback_days)))
    else:
        since_date = date.fromisoformat(args.since)

    audit: dict[str, Any] = {}
    hnx_df = fetch_hnx_lists(
        since=since_date,
        until=until_date,
        bronze_dir=Path(args.bronze_dir),
        use_cache=args.use_cache,
        audit_out=audit,
        initial_prev_full=initial_prev_full,
    )

    if args.incremental:
        final_hnx = _merge_hnx_incremental(existing_hnx, hnx_df)
    elif hnx_df.empty and not existing_hnx.empty:
        # Fail soft: never wipe committed HNX history if HNX is temporarily unreachable
        final_hnx = existing_hnx
    else:
        final_hnx = hnx_df

    combined = pd.concat([other_ex, final_hnx], ignore_index=True) if not other_ex.empty else final_hnx
    save_lists(combined, out_path)

    audit_path = Path(args.audit)
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    prev_audit: dict[str, Any] = {}
    if audit_path.exists():
        try:
            loaded = json.loads(audit_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev_audit = loaded
        except json.JSONDecodeError:
            prev_audit = {}

    if args.incremental or (hnx_df.empty and prev_audit):
        merged_audit = dict(prev_audit)
        merged_audit["total_rows"] = int(len(final_hnx))
        merged_audit["unique_tickers"] = int(final_hnx["ticker"].nunique()) if not final_hnx.empty else 0
        merged_audit["last_incremental_check"] = {
            "ran_at_utc": audit.get("generated_at_utc", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
            "since": since_date.isoformat(),
            "until": until_date.isoformat(),
            "fetched_rows": int(len(hnx_df)),
            "new_rows": max(0, int(len(final_hnx)) - int(len(existing_hnx))),
            "warnings": audit.get("warnings", []),
        }
    else:
        merged_audit = dict(audit)
        if "hose" in prev_audit:
            merged_audit["hose"] = prev_audit["hose"]

    audit_path.write_text(json.dumps(merged_audit, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "mode": "incremental" if args.incremental else "full",
        "output": str(out_path),
        "audit": str(audit_path),
        "total_rows": merged_audit.get("total_rows", int(len(final_hnx))),
        "unique_tickers": merged_audit.get("unique_tickers", 0),
        "full_list_quarters_count": merged_audit.get("full_list_quarters_count", 0),
        "missing_quarters": merged_audit.get("missing_quarters", []),
        "unparsed_notices": len(audit.get("unparsed_notices", [])),
        "skipped_non_excel": len(audit.get("skipped_non_excel", [])),
        "warnings": len(audit.get("warnings", [])),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Corporate actions crawler (CafeF) and adjusted-price gap checker.

Source (verified in docs/phase0/FEASIBILITY_REPORT.md):
  - CafeF Corporate Events AJAX:
      https://cafef.vn/du-lieu/Ajax/Events_RelatedNews_New.aspx?symbol={TICKER}&floorID=0&configID=2&PageIndex={PG}&PageSize=50&Type=2

Outputs:
  - `data/corporate_actions.csv`:
      ex_date, ticker, action_type, ratio_or_amount, source_url, fetched_at
  - `data/corporate_actions_audit.json`:
      crawl coverage, counts by action_type, failures, and `check_adjustment` mismatch report
      (mismatches are reported only, never auto-fixed).

Constraints:
  - Polite crawling: strictly <= 1.0 req/s per host with exponential backoff retries.
  - Resume-safe raw HTML cache under `data/bronze_corporate_actions/` (gitignored).
  - Tolerance `tol_pct` read from `config/data_sources.yml` (`corporate_actions.tol_pct`).

CLI:
  python -m ingestion.corporate_actions --resume
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import logging
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Sequence
import unicodedata

import pandas as pd
import requests
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

logger = logging.getLogger(__name__)

CAFEF_BASE_URL = "https://cafef.vn"
CAFEF_EVENTS_URL = "https://cafef.vn/du-lieu/Ajax/Events_RelatedNews_New.aspx"

DEFAULT_CONFIG_PATH = _REPO_ROOT / "config" / "data_sources.yml"
DEFAULT_UNIVERSE_PATH = _REPO_ROOT / "docs" / "phase0" / "full_market_universe.csv"
DEFAULT_BRONZE_DIR = _REPO_ROOT / "data" / "bronze_corporate_actions"
DEFAULT_OUTPUT_PATH = _REPO_ROOT / "data" / "corporate_actions.csv"
DEFAULT_AUDIT_PATH = _REPO_ROOT / "data" / "corporate_actions_audit.json"
DEFAULT_OHLCV_PATH = _REPO_ROOT / "data" / "vn_market_ohlcv.csv.gz"
DEFAULT_OHLCV_AUDIT_PATH = _REPO_ROOT / "data" / "vn_market_ohlcv_audit.json"
DEFAULT_DISCLOSURE_EVENTS_PATH = _REPO_ROOT / "data" / "disclosure_events.csv"

BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://cafef.vn/",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

CORPORATE_ACTION_COLUMNS: list[str] = [
    "ex_date",
    "ticker",
    "action_type",
    "ratio_or_amount",
    "source_url",
    "fetched_at",
]

VALID_ACTION_TYPES: tuple[str, ...] = (
    "cash_dividend",
    "stock_dividend",
    "bonus",
    "rights",
    "split",
)

ADJUSTMENT_CHECK_COLUMNS: list[str] = [
    "ticker",
    "ex_date",
    "prev_date",
    "action_type",
    "ratio_or_amount",
    "prev_close",
    "ex_close",
    "prev_adj_close",
    "ex_adj_close",
    "observed_k_ratio",
    "theoretical_k_ratio",
    "abs_err_pct",
    "tol_pct",
    "status",
    "source_url",
]

# CafeF caps PageSize at 30 items per HTML fragment even when PageSize=50 is requested.
CAFEF_EFFECTIVE_PAGE_SIZE = 30

_EX_DATE_RE = re.compile(
    r"(\d{1,2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{4})\s*,?\s*ngày\s+gdkhq",
    re.IGNORECASE,
)
_VND_AMOUNT_RE = re.compile(
    r"(\d{1,3}(?:\.\d{3})+(?:,\d{1,4})?(?!\d)|\d{1,2},\d{3}(?!\d)|\d{2,5}(?:[.,]\d{1,4})?)\s*"
    r"(?:đ/cp|đồng/cp|vnd/cp|đồng/cổ\s*phiếu|đ/cổ\s*phiếu)",
    re.IGNORECASE,
)
_VN_NUM_TOKEN = r"(?:\d{1,3}(?:\.\d{3})+(?:,\d+)?(?!\d)|\d+(?:[.,]\d+)?)"
_RATIO_COLON_RE = re.compile(rf"({_VN_NUM_TOKEN})\s*:\s*({_VN_NUM_TOKEN})")
_RATIO_OR_PCT_RE = re.compile(
    rf"({_VN_NUM_TOKEN}\s*:\s*{_VN_NUM_TOKEN}|\d+(?:[.,]\d+)?\s*%)"
)
_RIGHTS_PRICE_RE = re.compile(
    r"(?:(?:giá(?:\s+phát\s+hành|\s+chào\s+bán|\s+bán)?\s*)?"
    r"(\d{1,3}(?:\.\d{3})+(?:,\d{1,4})?(?!\d)|\d{4,6})\s*(?:đ/cp|đồng/cp|đồng|vnd/cp|vnd)"
    r"|giá(?:\s+phát\s+hành|\s+chào\s+bán|\s+bán)?\s*(\d{1,3}(?:\.\d{3})+(?:,\d{1,4})?(?!\d)|\d{4,6}))",
    re.IGNORECASE,
)


def load_corporate_actions_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load the `corporate_actions` section from `config/data_sources.yml`."""
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected YAML mapping in {path}, got {type(data).__name__}")
    section = data.get("corporate_actions") or {}
    if not isinstance(section, dict) or "tol_pct" not in section:
        raise KeyError(f"Missing required `corporate_actions.tol_pct` in {path}")
    cafef_cfg = section.get("cafef") or {}
    return {
        "tol_pct": float(section["tol_pct"]),
        "max_rps": min(max(float(cafef_cfg.get("max_rps", 1.0)), 0.1), 1.0),
        "timeout_s": float(cafef_cfg.get("timeout_s", 20.0)),
        "max_retries": int(cafef_cfg.get("max_retries", 3)),
        "backoff_base_s": float(cafef_cfg.get("backoff_base_s", 1.5)),
        "page_size": int(cafef_cfg.get("page_size", 50)),
        "max_pages": int(cafef_cfg.get("max_pages", 5)),
    }


def _normalize_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text or "")).strip()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_vnd_number(raw: str) -> float | None:
    """Parse Vietnamese integer/decimal currency string (e.g. '1.500', '1.055,1', '2,500', '500')."""
    s = raw.strip()
    if not s:
        return None
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):
        return float(s.replace(".", "").replace(",", "."))
    if re.fullmatch(r"\d{1,2},\d{3}", s):
        return float(s.replace(",", ""))
    s_norm = s.replace(",", ".")
    try:
        return float(s_norm)
    except ValueError:
        return None


def _format_vnd_amount(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val))} VND/share"
    return f"{val:.2f}".rstrip("0").rstrip(".") + " VND/share"


def _parse_ratio_side(raw: str, *, allow_dot_thousands: bool = True) -> float | None:
    """Parse one side of a Vietnamese ratio (e.g. '10.000', '1.000', '30.217', '124,9999297')."""
    s = raw.strip()
    if not s:
        return None
    if allow_dot_thousands and re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):
        return float(s.replace(".", "").replace(",", "."))
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def _format_ratio_side(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.10f}".rstrip("0").rstrip(".")


def _normalize_ratio_token(raw: str) -> str:
    s = re.sub(r"\s+", "", raw)
    if ":" in s:
        left, right = s.split(":", 1)
        # Left side (ratio base, e.g. 1.000, 10.000, 100.000) uses '.' as Vietnamese thousands.
        lf = _parse_ratio_side(left, allow_dot_thousands=True)
        # Right side uses '.' as thousands only when base >= 1000 (e.g. 100.000:30.217)
        # or when a comma decimal follows (e.g. 1.000,5); for base 100 (e.g. 100:20.520),
        # '.' is a decimal point.
        right_is_thousands = ("," in right) or (lf is not None and lf >= 1000.0)
        rf = _parse_ratio_side(right, allow_dot_thousands=right_is_thousands)
        if lf is not None and rf is not None:
            return f"{_format_ratio_side(lf)}:{_format_ratio_side(rf)}"
        return s.replace(",", ".")
    return s.replace(",", ".")


def _parse_ratio_fraction(ratio_str: str) -> float | None:
    """Convert canonical 'a:b' (new/old = b/a) or 'p%' (p/100) into new shares per old share."""
    s = ratio_str.strip().replace(",", ".")
    m_colon = re.match(r"^(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)$", s)
    if m_colon:
        a, b = float(m_colon.group(1)), float(m_colon.group(2))
        if a > 0 and b > 0:
            return b / a
        return None
    m_pct = re.match(r"^(\d+(?:\.\d+)?)\s*%$", s)
    if m_pct:
        p = float(m_pct.group(1))
        if p > 0:
            return p / 100.0
    return None


def _extract_ratio_from_segment(seg: str) -> str | None:
    """Extract a ratio ('a:b' or 'p%') following 'tỷ lệ' or inside parentheses in a clause."""
    m_tl = re.search(
        rf"tỷ\s*lệ\s*\(?\s*({_VN_NUM_TOKEN}\s*:\s*{_VN_NUM_TOKEN}|\d+(?:[.,]\d+)?\s*%)",
        seg,
        re.IGNORECASE,
    )
    if m_tl:
        return _normalize_ratio_token(m_tl.group(1))
    m_paren = re.search(
        rf"\(\s*({_VN_NUM_TOKEN}\s*:\s*{_VN_NUM_TOKEN}|\d+(?:[.,]\d+)?\s*%)\s*\)",
        seg,
        re.IGNORECASE,
    )
    if m_paren:
        return _normalize_ratio_token(m_paren.group(1))
    m_colon = _RATIO_COLON_RE.search(seg)
    if m_colon:
        return _normalize_ratio_token(m_colon.group(0))
    return None


def _normalize_source_url(href: str, ticker: str) -> str:
    h = (href or "").strip()
    if not h:
        return f"{CAFEF_EVENTS_URL}?symbol={ticker.upper()}&floorID=0&configID=2&PageIndex=1&PageSize=50&Type=2"
    if h.startswith("http://") or h.startswith("https://"):
        return h
    if h.startswith("/"):
        return CAFEF_BASE_URL + h
    return CAFEF_BASE_URL + "/" + h


def parse_action_from_title(
    ticker: str,
    title: str,
    href: str,
    *,
    fetched_at: str | None = None,
) -> list[dict[str, str]]:
    """Parse zero, one, or multiple corporate actions from a CafeF GDKHQ announcement title."""
    norm_title = _normalize_text(title)
    m_dt = _EX_DATE_RE.search(norm_title)
    if not m_dt:
        return []

    day, month, year = int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3))
    try:
        ex_date_str = date(year, month, day).isoformat()
    except ValueError:
        return []

    tk = ticker.strip().upper()
    ts = fetched_at or _utc_now_iso()
    src_url = _normalize_source_url(href, tk)
    body = norm_title[m_dt.end() :].strip().lower()
    if not body:
        return []

    out: list[dict[str, str]] = []

    # Locate optional rights issue span so its subscription price (e.g. 10.000 đ/cp)
    # is never misclassified as a cash dividend.
    rights_kw_re = re.compile(
        r"(?:bán\s+ưu\s+đãi|quyền\s+mua(?!\s+trái\s+phiếu)|"
        r"phát\s+hành\s+thêm|chào\s+bán\s+thêm|"
        r"chào\s+bán\s+(?:cổ\s*phiếu|cp)\s+(?:ra\s+công\s+chúng|cho\s+(?:cổ\s*đông|cđhh))|"
        r"mua\s+(?:cổ\s*phiếu|cp)\s+phát\s+hành\s+thêm)",
        re.IGNORECASE,
    )
    bonus_kw_re = re.compile(
        r"(?:thưởng\s*(?:cp|cổ\s*phiếu)|cổ\s*phiếu\s*thưởng|"
        r"tăng\s*vốn(?:\s+cổ\s*phần)?\s+từ\s+(?:nguồn\s+vốn\s+chủ\s+sở\s+hữu|nguồn\s+vcsh|nvcsh)|"
        r"từ\s+nguồn\s+vốn\s+chủ\s+sở\s+hữu|từ\s+nguồn\s+vcsh|từ\s+nvcsh)",
        re.IGNORECASE,
    )
    stock_div_kw_re = re.compile(
        r"(?:(?:nhận|trả|chi\s*trả)\s+cổ\s*tức(?:\s+[^,;()]{0,35})?\s+(?:bằng\s+)?(?:cổ\s*phiếu|cp)\b|"
        r"bằng\s+(?:cổ\s*phiếu|cp)\b|"
        r"và\s+(?:bằng\s+)?(?:cổ\s*phiếu|cp)\b|"
        r"phát\s+hành\s+(?:cổ\s*phiếu|cp)\s+(?:để\s+)?trả\s+cổ\s*tức)",
        re.IGNORECASE,
    )
    split_kw_re = re.compile(
        r"(?:tách\s+(?:cổ\s*phiếu|cp)|chia\s+tách\s+(?:cổ\s*phiếu|cp)|gộp\s+(?:cổ\s*phiếu|cp))",
        re.IGNORECASE,
    )

    # Identify start positions of non-cash clauses to bound clause segments cleanly.
    m_rights = rights_kw_re.search(body)
    m_bonus = bonus_kw_re.search(body)
    m_stock = stock_div_kw_re.search(body)
    m_split = split_kw_re.search(body)

    # Bond-only rights (e.g. "quyền mua trái phiếu") are excluded; guard against
    # "bán ưu đãi trái phiếu" as well.
    if m_rights is not None:
        r_tail = body[m_rights.start() : m_rights.start() + 60]
        if "trái phiếu" in r_tail and "cổ phiếu" not in r_tail and "cp" not in r_tail:
            m_rights = None

    def _slice_clause(start_idx: int, other_starts: Sequence[int]) -> str:
        later = [pos for pos in other_starts if pos > start_idx]
        end_idx = min(later) if later else len(body)
        return body[start_idx:end_idx]

    clause_starts = [
        m.start() for m in (m_rights, m_bonus, m_stock, m_split) if m is not None
    ]

    # Build a copy of body with the rights clause blanked out for cash dividend extraction.
    body_for_cash = body
    if m_rights is not None:
        r_seg = _slice_clause(m_rights.start(), clause_starts)
        # Also stop rights segment before an AGM / separate dividend clause after comma/&
        m_next_div = re.search(r"[,;&]\s*(?:trả|chi\s*trả|tạm\s*ứng|thanh\s*toán)\s+cổ\s*tức", r_seg)
        if m_next_div:
            r_seg = r_seg[: m_next_div.start()]
        r_end = m_rights.start() + len(r_seg)
        body_for_cash = body[: m_rights.start()] + (" " * len(r_seg)) + body[r_end:]

        rat_str = _extract_ratio_from_segment(r_seg) or "unspecified"
        m_pr = _RIGHTS_PRICE_RE.search(r_seg)
        if m_pr:
            pr_raw = m_pr.group(1) or m_pr.group(2)
            pr_val = _parse_vnd_number(pr_raw)
            if pr_val is not None and pr_val > 0:
                rat_str = f"{rat_str} @ {int(round(pr_val))} VND"
        out.append(
            {
                "ex_date": ex_date_str,
                "ticker": tk,
                "action_type": "rights",
                "ratio_or_amount": rat_str,
                "source_url": src_url,
                "fetched_at": ts,
            }
        )

    # 1. Cash dividend: explicit VND/share amounts (outside rights clause) or "bằng tiền ... X%"
    cash_amounts: list[float] = []
    if "cổ tức" in body_for_cash or "tiền" in body_for_cash or "đ/cp" in body_for_cash or "đồng/cp" in body_for_cash:
        for m_c in _VND_AMOUNT_RE.finditer(body_for_cash):
            # Skip amounts immediately preceded by "giá " (e.g. issue price outside rights kw)
            prefix = body_for_cash[max(0, m_c.start() - 18) : m_c.start()]
            if re.search(r"giá\s*(?:phát\s*hành|bán|mua)?\s*$", prefix):
                continue
            amt = _parse_vnd_number(m_c.group(1))
            if amt is not None and 0 < amt <= 200_000:
                cash_amounts.append(amt)

    if cash_amounts:
        # Guard against titles stating "tổng X đ/cp (đợt 1 Y đ/cp, đợt 2 Z đ/cp)"
        if len(cash_amounts) >= 3 and abs(cash_amounts[0] - sum(cash_amounts[1:])) < 1e-6:
            total_cash = cash_amounts[0]
        else:
            total_cash = sum(cash_amounts)
        out.append(
            {
                "ex_date": ex_date_str,
                "ticker": tk,
                "action_type": "cash_dividend",
                "ratio_or_amount": _format_vnd_amount(total_cash),
                "source_url": src_url,
                "fetched_at": ts,
            }
        )
    else:
        cash_pct_matches = list(
            re.finditer(
                r"bằng\s+tiền(?:\s+mặt)?\s*(?:\(\s*)?(?:tỷ\s*lệ\s*)?(\d+(?:[.,]\d+)?)\s*%",
                body_for_cash,
                re.IGNORECASE,
            )
        )
        if not cash_pct_matches:
            # Handle "trả cổ tức năm 2024 bằng tiền mặt, tỷ lệ 10%"
            cash_pct_matches = list(
                re.finditer(
                    r"bằng\s+tiền(?:\s+mặt)?[^,;()]{0,25}?tỷ\s*lệ\s*(\d+(?:[.,]\d+)?)\s*%",
                    body_for_cash,
                    re.IGNORECASE,
                )
            )
        if cash_pct_matches:
            pct_vals = [float(m.group(1).replace(",", ".")) for m in cash_pct_matches]
            # VN par value = 10,000 VND/share => X% = X * 100 VND/share
            total_cash = sum(pct_vals) * 100.0
            if total_cash > 0:
                out.append(
                    {
                        "ex_date": ex_date_str,
                        "ticker": tk,
                        "action_type": "cash_dividend",
                        "ratio_or_amount": _format_vnd_amount(total_cash),
                        "source_url": src_url,
                        "fetched_at": ts,
                    }
                )

    # 2. Stock dividend
    stock_ratio: str | None = None
    if m_stock is not None:
        s_seg = _slice_clause(m_stock.start(), clause_starts)
        stock_ratio = _extract_ratio_from_segment(s_seg)
    elif "cổ tức" in body_for_cash:
        # Implicit stock dividend phrasing like "chi trả cổ tức năm 2021 (100:25)"
        non_stock_starts = [m.start() for m in (m_rights, m_bonus, m_split) if m is not None]
        div_idx = body_for_cash.find("cổ tức")
        div_seg = _slice_clause(div_idx, non_stock_starts)
        m_impl = _RATIO_COLON_RE.search(div_seg)
        if m_impl:
            stock_ratio = _normalize_ratio_token(m_impl.group(0))

    if stock_ratio:
        out.append(
            {
                "ex_date": ex_date_str,
                "ticker": tk,
                "action_type": "stock_dividend",
                "ratio_or_amount": stock_ratio,
                "source_url": src_url,
                "fetched_at": ts,
            }
        )

    # 3. Bonus shares (thưởng cp / tăng vốn từ nguồn VCSH)
    if m_bonus is not None:
        b_seg = _slice_clause(m_bonus.start(), clause_starts)
        b_ratio = _extract_ratio_from_segment(b_seg)
        if b_ratio:
            out.append(
                {
                    "ex_date": ex_date_str,
                    "ticker": tk,
                    "action_type": "bonus",
                    "ratio_or_amount": b_ratio,
                    "source_url": src_url,
                    "fetched_at": ts,
                }
            )

    # 4. Split
    if m_split is not None:
        sp_seg = _slice_clause(m_split.start(), clause_starts)
        sp_ratio = _extract_ratio_from_segment(sp_seg) or "unspecified"
        out.append(
            {
                "ex_date": ex_date_str,
                "ticker": tk,
                "action_type": "split",
                "ratio_or_amount": sp_ratio,
                "source_url": src_url,
                "fetched_at": ts,
            }
        )

    return out


class _CafefEventsHTMLParser(HTMLParser):
    """Lightweight stdlib HTML parser for CafeF Events_RelatedNews_New.aspx fragments."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict[str, str]] = []
        self._in_li = False
        self._in_time = False
        self._in_a = False
        self._cur_time: list[str] = []
        self._cur_href = ""
        self._cur_title = ""
        self._cur_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "li":
            self._in_li = True
            self._cur_time = []
            self._cur_href = ""
            self._cur_title = ""
            self._cur_text = []
        elif self._in_li and t == "span" and "timetitle" in attr_map.get("class", "").lower():
            self._in_time = True
        elif self._in_li and t == "a":
            self._in_a = True
            self._cur_href = attr_map.get("href", "")
            self._cur_title = attr_map.get("title", "")

    def handle_data(self, data: str) -> None:
        if self._in_time:
            self._cur_time.append(data)
        if self._in_a:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "span" and self._in_time:
            self._in_time = False
        elif t == "a" and self._in_a:
            self._in_a = False
        elif t == "li" and self._in_li:
            self._in_li = False
            title = _normalize_text(self._cur_title) or _normalize_text("".join(self._cur_text))
            time_str = _normalize_text("".join(self._cur_time))
            if title or self._cur_href:
                self.items.append(
                    {
                        "time": time_str,
                        "title": title,
                        "href": self._cur_href.strip(),
                    }
                )


def extract_cafef_event_items(html: str) -> tuple[list[dict[str, str]], date | None]:
    """Extract raw <li> items and the oldest posted date from a CafeF events HTML fragment."""
    parser = _CafefEventsHTMLParser()
    parser.feed(html or "")
    parser.close()

    oldest: date | None = None
    for item in parser.items:
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", item.get("time", ""))
        if m:
            try:
                d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
                if oldest is None or d < oldest:
                    oldest = d
            except ValueError:
                pass
    return parser.items, oldest


def parse_cafef_events_html(
    html: str,
    ticker: str,
    *,
    fetched_at: str | None = None,
    since: date | str | None = None,
) -> pd.DataFrame:
    """Parse a CafeF events HTML page into canonical corporate-actions rows."""
    ts = fetched_at or _utc_now_iso()
    since_str = since.isoformat() if isinstance(since, date) else (str(since) if since else None)
    items, _ = extract_cafef_event_items(html)
    rows: list[dict[str, str]] = []
    for item in items:
        parsed = parse_action_from_title(
            ticker,
            item["title"],
            item["href"],
            fetched_at=ts,
        )
        for rec in parsed:
            if since_str and rec["ex_date"] < since_str:
                continue
            rows.append(rec)

    if not rows:
        return pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS)

    df = pd.DataFrame(rows, columns=CORPORATE_ACTION_COLUMNS)
    df = df.drop_duplicates(
        subset=["ex_date", "ticker", "action_type", "ratio_or_amount"]
    ).sort_values(
        ["ex_date", "ticker", "action_type", "ratio_or_amount"]
    ).reset_index(drop=True)
    return df


def _parse_action_effect(action_type: str, ratio_or_amount: str) -> tuple[str, Any] | None:
    """Parse one action row into its adjustment parameter, or None if uncomputable."""
    atype = str(action_type).strip().lower()
    raw = str(ratio_or_amount).strip()
    if not raw or raw.lower() == "unspecified":
        return None

    if atype == "cash_dividend":
        m = re.match(r"^(\d+(?:\.\d+)?)\s*vnd", raw, re.IGNORECASE)
        if not m:
            return None
        return ("cash", float(m.group(1)) / 1000.0)

    if atype in ("stock_dividend", "bonus"):
        frac = _parse_ratio_fraction(raw)
        if frac is None:
            return None
        return ("free_share", frac)

    if atype == "rights":
        m = re.match(
            r"^(\d+(?:\.\d+)?\s*:\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*%)\s*@\s*(\d+(?:\.\d+)?)\s*vnd",
            raw,
            re.IGNORECASE,
        )
        if not m:
            # Subscription price missing -> cannot compute exact theoretical ex-rights price
            return None
        frac = _parse_ratio_fraction(m.group(1))
        if frac is None:
            return None
        p_sub_k = float(m.group(2)) / 1000.0
        return ("rights", (frac, p_sub_k))

    if atype == "split":
        m = _RATIO_COLON_RE.match(raw)
        if not m:
            return None
        a, b = float(m.group(1)), float(m.group(2))
        if a <= 0 or b <= 0:
            return None
        return ("split", b / a)

    return None


def evaluate_adjustments(
    ohlcv: pd.DataFrame,
    actions: pd.DataFrame,
    tol_pct: float | None = None,
    *,
    config_path: Path | str | None = None,
) -> pd.DataFrame:
    """Evaluate observed vs theoretical ex-date adj_close adjustment factors.

    Groups simultaneous actions by `(ticker, ex_date)` and applies the official HOSE/HNX
    combined reference-price formula:
        P_ref = (P_prev - D + sum(r_j * P_sub_j)) / ((1 + r_free + sum(r_j)) * split_factor)
        theoretical_k_ratio = P_ref / P_prev
        observed_k_ratio = (adj_close_{t-1} / close_{t-1}) / (adj_close_t / close_t)

    Ex-dates with any uncomputable action (e.g. a rights issue lacking subscription price)
    or absent from `ohlcv` are skipped rather than generating false mismatches.
    """
    effective_tol = (
        float(tol_pct)
        if tol_pct is not None
        else float(load_corporate_actions_config(config_path)["tol_pct"])
    )
    if ohlcv is None or ohlcv.empty or actions is None or actions.empty:
        return pd.DataFrame(columns=ADJUSTMENT_CHECK_COLUMNS)

    act = actions.copy()
    act["ticker"] = act["ticker"].astype(str).str.strip().str.upper()
    act["ex_date"] = pd.to_datetime(act["ex_date"], errors="coerce").dt.strftime("%Y-%m-%d")
    act = act.dropna(subset=["ex_date"]).drop_duplicates(
        subset=["ex_date", "ticker", "action_type", "ratio_or_amount"]
    )
    if act.empty:
        return pd.DataFrame(columns=ADJUSTMENT_CHECK_COLUMNS)

    px = ohlcv[["date", "ticker", "close", "adj_close"]].copy()
    px["ticker"] = px["ticker"].astype(str).str.strip().str.upper()
    px["date_str"] = pd.to_datetime(px["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    px["close"] = pd.to_numeric(px["close"], errors="coerce")
    px["adj_close"] = pd.to_numeric(px["adj_close"], errors="coerce")
    px = px.dropna(subset=["date_str", "close", "adj_close"])
    px = px.sort_values(["ticker", "date_str"]).drop_duplicates(
        subset=["ticker", "date_str"], keep="last"
    )

    # Index OHLCV per ticker once for fast O(1) lookup across all 711 tickers.
    by_ticker: dict[str, tuple[list[str], dict[str, int], list[float], list[float]]] = {}
    for tk, grp in px.groupby("ticker", sort=False):
        dates = grp["date_str"].tolist()
        date_to_idx = {d: i for i, d in enumerate(dates)}
        closes = grp["close"].astype(float).tolist()
        adjs = grp["adj_close"].astype(float).tolist()
        by_ticker[str(tk)] = (dates, date_to_idx, closes, adjs)

    results: list[dict[str, Any]] = []
    for (tk, ex_str), grp in act.groupby(["ticker", "ex_date"], sort=True):
        series = by_ticker.get(str(tk))
        if series is None:
            continue
        dates, date_to_idx, closes, adjs = series
        idx = date_to_idx.get(str(ex_str))
        if idx is None or idx == 0:
            continue

        p_prev = closes[idx - 1]
        p_curr = closes[idx]
        adj_prev = adjs[idx - 1]
        adj_curr = adjs[idx]
        if p_prev <= 0 or p_curr <= 0 or adj_prev <= 0 or adj_curr <= 0:
            continue

        div_k = 0.0
        r_free = 0.0
        rights_terms: list[tuple[float, float]] = []
        split_factor = 1.0
        uncomputable = False

        grp_sorted = grp.sort_values(["action_type", "ratio_or_amount"])
        for _, row in grp_sorted.iterrows():
            eff = _parse_action_effect(row["action_type"], row["ratio_or_amount"])
            if eff is None:
                uncomputable = True
                break
            kind, val = eff
            if kind == "cash":
                div_k += float(val)
            elif kind == "free_share":
                r_free += float(val)
            elif kind == "rights":
                rights_terms.append(val)
            elif kind == "split":
                split_factor *= float(val)

        if uncomputable:
            continue

        # Under HOSE/HNX rules, rights issue adjusts reference price only when subscription
        # price is strictly below the cum-rights price (in-the-money).
        itm_rights = [(r, ps) for r, ps in rights_terms if ps < (p_prev - div_k)]
        num = p_prev - div_k + sum(r * ps for r, ps in itm_rights)
        den = (1.0 + r_free + sum(r for r, _ in itm_rights)) * split_factor
        if num <= 0 or den <= 0:
            continue

        theo_ratio = (num / den) / p_prev
        if theo_ratio <= 0:
            continue

        k_prev = adj_prev / p_prev
        k_curr = adj_curr / p_curr
        obs_ratio = k_prev / k_curr
        abs_err_pct = abs(obs_ratio - theo_ratio) / theo_ratio * 100.0
        status = "MATCH" if abs_err_pct <= effective_tol else "MISMATCH"

        action_types = "+".join(grp_sorted["action_type"].astype(str).tolist())
        ratios = " + ".join(grp_sorted["ratio_or_amount"].astype(str).tolist())
        urls = " | ".join(dict.fromkeys(grp_sorted["source_url"].astype(str).tolist()))

        results.append(
            {
                "ticker": str(tk),
                "ex_date": str(ex_str),
                "prev_date": dates[idx - 1],
                "action_type": action_types,
                "ratio_or_amount": ratios,
                "prev_close": round(p_prev, 4),
                "ex_close": round(p_curr, 4),
                "prev_adj_close": round(adj_prev, 4),
                "ex_adj_close": round(adj_curr, 4),
                "observed_k_ratio": round(obs_ratio, 5),
                "theoretical_k_ratio": round(theo_ratio, 5),
                "abs_err_pct": round(abs_err_pct, 4),
                "tol_pct": effective_tol,
                "status": status,
                "source_url": urls,
            }
        )

    if not results:
        return pd.DataFrame(columns=ADJUSTMENT_CHECK_COLUMNS)
    return pd.DataFrame(results, columns=ADJUSTMENT_CHECK_COLUMNS).sort_values(
        ["ex_date", "ticker"]
    ).reset_index(drop=True)


def check_adjustment(
    ohlcv: pd.DataFrame,
    actions: pd.DataFrame,
    tol_pct: float | None = None,
    *,
    config_path: Path | str | None = None,
) -> pd.DataFrame:
    """Return all corporate-action ex-dates whose observed adj_close factor mismatches theory.

    Parameters
    ----------
    ohlcv : pd.DataFrame
        Historical OHLCV with columns `date, ticker, close, adj_close`.
    actions : pd.DataFrame
        Corporate actions with `CORPORATE_ACTION_COLUMNS`.
    tol_pct : float | None
        Maximum allowed relative error (%) between observed and theoretical adjustment ratio.
        When None, loaded from `config/data_sources.yml` (`corporate_actions.tol_pct`).
    """
    evaluated = evaluate_adjustments(ohlcv, actions, tol_pct=tol_pct, config_path=config_path)
    if evaluated.empty:
        return pd.DataFrame(columns=ADJUSTMENT_CHECK_COLUMNS)
    return evaluated.loc[evaluated["status"] == "MISMATCH"].reset_index(drop=True)


class _HostPacer:
    """Strict rate limiter enforcing at most `max_rps` (hard-capped at 1.0 req/s)."""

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
        self._last_ts: float | None = None

    def wait(self) -> None:
        now = self._monotonic()
        if self._last_ts is not None:
            elapsed = now - self._last_ts
            if elapsed < self.min_interval:
                self._sleep(self.min_interval - elapsed)
        self._last_ts = self._monotonic()


def _fetch_cafef_events_page(
    session: Any,
    ticker: str,
    page: int,
    *,
    pacer: _HostPacer,
    page_size: int = 50,
    timeout_s: float = 20.0,
    max_retries: int = 3,
    backoff_base_s: float = 1.5,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    params = {
        "symbol": ticker.upper(),
        "floorID": 0,
        "configID": 2,
        "PageIndex": page,
        "PageSize": page_size,
        "Type": 2,
    }
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        pacer.wait()
        try:
            resp = session.get(
                CAFEF_EVENTS_URL,
                params=params,
                headers=BROWSER_HEADERS,
                timeout=timeout_s,
            )
            resp.raise_for_status()
            return resp.text
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == max_retries - 1:
                break
            sleep(backoff_base_s * (2**attempt))
    raise RuntimeError(f"Failed fetching CafeF events for {ticker} page {page}: {last_exc}")


def load_universe_tickers(universe_path: Path | str = DEFAULT_UNIVERSE_PATH) -> list[str]:
    """Load sorted unique tickers from `docs/phase0/full_market_universe.csv`."""
    df = pd.read_csv(universe_path)
    if "ticker" not in df.columns:
        raise ValueError(f"Expected 'ticker' column in {universe_path}")
    tickers = sorted(
        {str(t).strip().upper() for t in df["ticker"].dropna().tolist() if str(t).strip()}
    )
    return tickers


def crawl_corporate_actions(
    tickers: Sequence[str] | None = None,
    *,
    since: date | str = "2018-01-01",
    universe_path: Path | str = DEFAULT_UNIVERSE_PATH,
    output_path: Path | str = DEFAULT_OUTPUT_PATH,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    ohlcv_path: Path | str | None = DEFAULT_OHLCV_PATH,
    config_path: Path | str | None = None,
    max_rps: float | None = None,
    max_pages: int | None = None,
    resume: bool = True,
    use_cache: bool = False,
    session: Any = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Crawl CafeF corporate actions for all tickers, write CSV, and run adjustment audit."""
    cfg = load_corporate_actions_config(config_path)
    eff_rps = min(max(float(max_rps if max_rps is not None else cfg["max_rps"]), 0.1), 1.0)
    eff_max_pages = int(max_pages if max_pages is not None else cfg["max_pages"])
    since_dt = (
        since
        if isinstance(since, date)
        else datetime.strptime(str(since), "%Y-%m-%d").date()
    )
    since_str = since_dt.isoformat()

    ticker_list = (
        sorted({str(t).strip().upper() for t in tickers if str(t).strip()})
        if tickers is not None
        else load_universe_tickers(universe_path)
    )

    out_path = Path(output_path)
    b_dir = Path(bronze_dir)
    b_dir.mkdir(parents=True, exist_ok=True)
    aud_path = Path(audit_path)

    sess = session
    if sess is None and not use_cache:
        sess = requests.Session()
        sess.headers.update(BROWSER_HEADERS)

    pacer = _HostPacer(max_rps=eff_rps, monotonic=monotonic, sleep=sleep)
    t0 = monotonic()

    frames: list[pd.DataFrame] = []
    failures: list[dict[str, Any]] = []
    cached_tickers = 0
    fetched_live_pages = 0
    tickers_with_actions = 0

    for idx, tk in enumerate(ticker_list, 1):
        meta_path = b_dir / f"cafef_{tk}_meta.json"
        meta: dict[str, Any] = {}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}

        ticker_frames: list[pd.DataFrame] = []
        ticker_used_cache_only = True
        pages_recorded = int(meta.get("pages_fetched", 0))
        meta_done = bool(meta.get("done", False)) and meta.get("since", "") <= since_str and int(
            meta.get("max_pages", 0)
        ) >= eff_max_pages

        if (resume or use_cache) and meta_done and pages_recorded > 0:
            fetched_ts = str(meta.get("fetched_at") or _utc_now_iso())
            for pg in range(1, pages_recorded + 1):
                html_path = b_dir / f"cafef_{tk}_p{pg}.html"
                if html_path.exists():
                    html = html_path.read_text(encoding="utf-8")
                    df_pg = parse_cafef_events_html(html, tk, fetched_at=fetched_ts, since=since_dt)
                    if not df_pg.empty:
                        ticker_frames.append(df_pg)
            cached_tickers += 1
        else:
            fetched_ts = str(meta.get("fetched_at") or _utc_now_iso())
            pages_fetched = 0
            completed = True
            for pg in range(1, eff_max_pages + 1):
                html_path = b_dir / f"cafef_{tk}_p{pg}.html"
                if (resume or use_cache) and html_path.exists():
                    html = html_path.read_text(encoding="utf-8")
                elif use_cache:
                    break
                else:
                    ticker_used_cache_only = False
                    fetched_ts = _utc_now_iso()
                    try:
                        html = _fetch_cafef_events_page(
                            sess,
                            tk,
                            pg,
                            pacer=pacer,
                            page_size=cfg["page_size"],
                            timeout_s=cfg["timeout_s"],
                            max_retries=cfg["max_retries"],
                            backoff_base_s=cfg["backoff_base_s"],
                            sleep=sleep,
                        )
                    except Exception as exc:  # noqa: BLE001 — fail soft per ticker, record failure
                        completed = False
                        failures.append({"ticker": tk, "page": pg, "error": str(exc)})
                        logger.warning("CafeF fetch failed for %s p%d: %s", tk, pg, exc)
                        break
                    html_path.write_text(html, encoding="utf-8")
                    fetched_live_pages += 1

                pages_fetched = pg
                items, oldest_post = extract_cafef_event_items(html)
                df_pg = parse_cafef_events_html(html, tk, fetched_at=fetched_ts, since=since_dt)
                if not df_pg.empty:
                    ticker_frames.append(df_pg)

                # Stop paginating once a page is short or already older than `since`
                if len(items) < CAFEF_EFFECTIVE_PAGE_SIZE:
                    break
                if oldest_post is not None and oldest_post < since_dt:
                    break

            if ticker_used_cache_only and pages_fetched > 0:
                cached_tickers += 1

            if not use_cache:
                meta_path.write_text(
                    json.dumps(
                        {
                            "ticker": tk,
                            "since": since_str,
                            "max_pages": eff_max_pages,
                            "pages_fetched": pages_fetched,
                            "done": completed,
                            "fetched_at": fetched_ts,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )

        if ticker_frames:
            tk_df = pd.concat(ticker_frames, ignore_index=True)
            frames.append(tk_df)
            tickers_with_actions += 1

        if idx % 25 == 0 or idx == len(ticker_list):
            elapsed = monotonic() - t0
            print(
                f"[{idx:3d}/{len(ticker_list)}] live_pages={fetched_live_pages} "
                f"cached_tickers={cached_tickers} with_actions={tickers_with_actions} "
                f"failures={len(failures)} elapsed={elapsed:.1f}s",
                flush=True,
            )

    if frames:
        out_df = pd.concat(frames, ignore_index=True)[CORPORATE_ACTION_COLUMNS]
        out_df = (
            out_df.drop_duplicates(
                subset=["ex_date", "ticker", "action_type", "ratio_or_amount"]
            )
            .sort_values(["ex_date", "ticker", "action_type", "ratio_or_amount"])
            .reset_index(drop=True)
        )
    else:
        out_df = pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_df.to_csv(out_path, index=False)

    # Adjustment check against OHLCV (reported in audit JSON, never auto-fixed)
    adj_summary: dict[str, Any] = {
        "ohlcv_path": None,
        "tol_pct": cfg["tol_pct"],
        "evaluated_ex_dates": 0,
        "matches_count": 0,
        "mismatches_count": 0,
        "mismatches": [],
    }
    if ohlcv_path is not None and Path(ohlcv_path).exists():
        op = Path(ohlcv_path)
        ohlcv_df = pd.read_csv(op)
        evaluated = evaluate_adjustments(ohlcv_df, out_df, config_path=config_path)
        mismatches = (
            evaluated.loc[evaluated["status"] == "MISMATCH"].reset_index(drop=True)
            if not evaluated.empty
            else pd.DataFrame(columns=ADJUSTMENT_CHECK_COLUMNS)
        )
        rel_ohlcv = (
            op.resolve().relative_to(_REPO_ROOT).as_posix()
            if op.resolve().is_relative_to(_REPO_ROOT)
            else op.name
        )
        adj_summary = {
            "ohlcv_path": rel_ohlcv,
            "tol_pct": cfg["tol_pct"],
            "evaluated_ex_dates": int(len(evaluated)),
            "matches_count": int((evaluated["status"] == "MATCH").sum()) if not evaluated.empty else 0,
            "mismatches_count": int(len(mismatches)),
            "mismatches": mismatches.to_dict(orient="records"),
        }

    by_action_type = (
        {str(k): int(v) for k, v in sorted(out_df["action_type"].value_counts().items())}
        if not out_df.empty
        else {}
    )
    summary: dict[str, Any] = {
        "generated_at_utc": _utc_now_iso(),
        "source": "cafef_corporate_actions",
        "endpoint": CAFEF_EVENTS_URL,
        "since": since_str,
        "max_rps": eff_rps,
        "max_pages": eff_max_pages,
        "tickers_requested": len(ticker_list),
        "tickers_with_actions": tickers_with_actions,
        "cached_tickers": cached_tickers,
        "fetched_live_pages": fetched_live_pages,
        "total_rows": int(len(out_df)),
        "unique_tickers": int(out_df["ticker"].nunique()) if not out_df.empty else 0,
        "date_range": (
            [str(out_df["ex_date"].min()), str(out_df["ex_date"].max())]
            if not out_df.empty
            else [None, None]
        ),
        "by_action_type": by_action_type,
        "failures_count": len(failures),
        "failures": failures,
        "adjustment_check": adj_summary,
        "crawl_seconds": round(monotonic() - t0, 1),
    }

    aud_path.parent.mkdir(parents=True, exist_ok=True)
    aud_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def select_recent_event_tickers(
    *,
    as_of: date,
    lookback_days: int = 30,
    corporate_actions_path: Path | str | None = DEFAULT_OUTPUT_PATH,
    disclosure_events_path: Path | str | None = DEFAULT_DISCLOSURE_EVENTS_PATH,
    ohlcv_audit_path: Path | str | None = DEFAULT_OHLCV_AUDIT_PATH,
) -> list[str]:
    """Select tickers with events in the last `lookback_days` (corporate actions, disclosures, or OHLCV rescales)."""
    cutoff = (as_of - timedelta(days=max(1, int(lookback_days)))).isoformat()
    selected: set[str] = set()

    if corporate_actions_path is not None and Path(corporate_actions_path).exists():
        ca_df = pd.read_csv(corporate_actions_path, dtype=str)
        if not ca_df.empty and {"ex_date", "ticker"}.issubset(ca_df.columns):
            recent = ca_df.loc[ca_df["ex_date"].fillna("") >= cutoff, "ticker"]
            selected.update(str(t).strip().upper() for t in recent.dropna().tolist() if str(t).strip())

    if disclosure_events_path is not None and Path(disclosure_events_path).exists():
        ev_df = pd.read_csv(disclosure_events_path, dtype=str)
        if not ev_df.empty and {"event_date", "ticker"}.issubset(ev_df.columns):
            recent = ev_df.loc[ev_df["event_date"].fillna("") >= cutoff, "ticker"]
            selected.update(str(t).strip().upper() for t in recent.dropna().tolist() if str(t).strip())

    if ohlcv_audit_path is not None and Path(ohlcv_audit_path).exists():
        try:
            audit_obj = json.loads(Path(ohlcv_audit_path).read_text(encoding="utf-8"))
            last_upd = audit_obj.get("last_incremental_update") if isinstance(audit_obj, dict) else None
            per_tk = last_upd.get("per_ticker") if isinstance(last_upd, dict) else None
            if isinstance(per_tk, dict):
                for tk, rep in per_tk.items():
                    if isinstance(rep, dict) and rep.get("status") == "rescaled_and_appended":
                        selected.add(str(tk).strip().upper())
        except (OSError, ValueError):
            pass

    return sorted(selected)


def crawl_corporate_actions_incremental(
    tickers: Sequence[str] | None = None,
    *,
    as_of: date | None = None,
    lookback_days: int = 30,
    all_tickers: bool = False,
    since: date | str = "2018-01-01",
    universe_path: Path | str = DEFAULT_UNIVERSE_PATH,
    output_path: Path | str = DEFAULT_OUTPUT_PATH,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    ohlcv_path: Path | str | None = DEFAULT_OHLCV_PATH,
    disclosure_events_path: Path | str | None = DEFAULT_DISCLOSURE_EVENTS_PATH,
    ohlcv_audit_path: Path | str | None = DEFAULT_OHLCV_AUDIT_PATH,
    config_path: Path | str | None = None,
    max_rps: float | None = None,
    max_pages: int | None = None,
    session: Any = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Incremental corporate actions update: active tickers (last `lookback_days`) + new pages only, merged into existing CSV."""
    cfg = load_corporate_actions_config(config_path)
    eff_rps = min(max(float(max_rps if max_rps is not None else cfg["max_rps"]), 0.1), 1.0)
    eff_max_pages = int(max_pages if max_pages is not None else cfg["max_pages"])
    as_of_dt = as_of or date.today()
    since_dt = (
        since
        if isinstance(since, date)
        else datetime.strptime(str(since), "%Y-%m-%d").date()
    )
    since_str = since_dt.isoformat()

    out_path = Path(output_path)
    existing_df = (
        pd.read_csv(out_path, dtype=str)[CORPORATE_ACTION_COLUMNS]
        if out_path.exists()
        else pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS)
    )

    if tickers is not None:
        ticker_list = sorted({str(t).strip().upper() for t in tickers if str(t).strip()})
    elif all_tickers or existing_df.empty:
        ticker_list = load_universe_tickers(universe_path)
    else:
        ticker_list = select_recent_event_tickers(
            as_of=as_of_dt,
            lookback_days=lookback_days,
            corporate_actions_path=out_path,
            disclosure_events_path=disclosure_events_path,
            ohlcv_audit_path=ohlcv_audit_path,
        )

    existing_max_ex: dict[str, date] = {}
    if not existing_df.empty:
        for tk, grp in existing_df.groupby("ticker", sort=False):
            mx = str(grp["ex_date"].max() or "").strip()[:10]
            try:
                existing_max_ex[str(tk).strip().upper()] = date.fromisoformat(mx)
            except ValueError:
                pass

    b_dir = Path(bronze_dir)
    b_dir.mkdir(parents=True, exist_ok=True)
    aud_path = Path(audit_path)

    sess = session
    if sess is None:
        sess = requests.Session()
        sess.headers.update(BROWSER_HEADERS)

    pacer = _HostPacer(max_rps=eff_rps, monotonic=monotonic, sleep=sleep)
    t0 = monotonic()

    incoming_frames: list[pd.DataFrame] = []
    failures: list[dict[str, Any]] = []
    fetched_live_pages = 0

    for tk in ticker_list:
        prev_max = existing_max_ex.get(tk)
        stop_date = (
            max(since_dt, prev_max - timedelta(days=max(1, int(lookback_days))))
            if prev_max is not None
            else since_dt
        )
        for pg in range(1, eff_max_pages + 1):
            fetched_ts = _utc_now_iso()
            try:
                html = _fetch_cafef_events_page(
                    sess,
                    tk,
                    pg,
                    pacer=pacer,
                    page_size=cfg["page_size"],
                    timeout_s=cfg["timeout_s"],
                    max_retries=cfg["max_retries"],
                    backoff_base_s=cfg["backoff_base_s"],
                    sleep=sleep,
                )
            except Exception as exc:  # noqa: BLE001 — fail soft per ticker
                failures.append({"ticker": tk, "page": pg, "error": str(exc)})
                logger.warning("CafeF incremental fetch failed for %s p%d: %s", tk, pg, exc)
                break
            fetched_live_pages += 1
            (b_dir / f"cafef_{tk}_p{pg}.html").write_text(html, encoding="utf-8")

            items, oldest_post = extract_cafef_event_items(html)
            df_pg = parse_cafef_events_html(html, tk, fetched_at=fetched_ts, since=since_dt)
            if not df_pg.empty:
                incoming_frames.append(df_pg)

            # Stop once we reach a short page or already-covered history (only fetch new pages)
            if len(items) < CAFEF_EFFECTIVE_PAGE_SIZE:
                break
            if oldest_post is not None and oldest_post < stop_date:
                break

    parts: list[pd.DataFrame] = []
    if not existing_df.empty:
        parts.append(existing_df[CORPORATE_ACTION_COLUMNS])
    if incoming_frames:
        parts.append(pd.concat(incoming_frames, ignore_index=True)[CORPORATE_ACTION_COLUMNS])

    if parts:
        # Existing rows first so keep="first" preserves original fetched_at on unchanged keys
        out_df = (
            pd.concat(parts, ignore_index=True)
            .drop_duplicates(
                subset=["ex_date", "ticker", "action_type", "ratio_or_amount"],
                keep="first",
            )
            .sort_values(["ex_date", "ticker", "action_type", "ratio_or_amount"])
            .reset_index(drop=True)
        )
    else:
        out_df = pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_df.to_csv(out_path, index=False)

    adj_summary: dict[str, Any] = {
        "ohlcv_path": None,
        "tol_pct": cfg["tol_pct"],
        "evaluated_ex_dates": 0,
        "matches_count": 0,
        "mismatches_count": 0,
        "mismatches": [],
    }
    if ohlcv_path is not None and Path(ohlcv_path).exists():
        op = Path(ohlcv_path)
        ohlcv_df = pd.read_csv(op)
        evaluated = evaluate_adjustments(ohlcv_df, out_df, config_path=config_path)
        mismatches = (
            evaluated.loc[evaluated["status"] == "MISMATCH"].reset_index(drop=True)
            if not evaluated.empty
            else pd.DataFrame(columns=ADJUSTMENT_CHECK_COLUMNS)
        )
        rel_ohlcv = (
            op.resolve().relative_to(_REPO_ROOT).as_posix()
            if op.resolve().is_relative_to(_REPO_ROOT)
            else op.name
        )
        adj_summary = {
            "ohlcv_path": rel_ohlcv,
            "tol_pct": cfg["tol_pct"],
            "evaluated_ex_dates": int(len(evaluated)),
            "matches_count": int((evaluated["status"] == "MATCH").sum()) if not evaluated.empty else 0,
            "mismatches_count": int(len(mismatches)),
            "mismatches": mismatches.to_dict(orient="records"),
        }

    by_action_type = (
        {str(k): int(v) for k, v in sorted(out_df["action_type"].value_counts().items())}
        if not out_df.empty
        else {}
    )
    summary: dict[str, Any] = {
        "generated_at_utc": _utc_now_iso(),
        "mode": "incremental",
        "as_of": as_of_dt.isoformat(),
        "lookback_days": int(lookback_days),
        "all_tickers": bool(all_tickers),
        "source": "cafef_corporate_actions",
        "endpoint": CAFEF_EVENTS_URL,
        "since": since_str,
        "max_rps": eff_rps,
        "max_pages": eff_max_pages,
        "tickers_requested": len(ticker_list),
        "tickers_with_actions": int(out_df["ticker"].nunique()) if not out_df.empty else 0,
        "fetched_live_pages": fetched_live_pages,
        "new_rows": max(0, int(len(out_df)) - int(len(existing_df))),
        "total_rows": int(len(out_df)),
        "unique_tickers": int(out_df["ticker"].nunique()) if not out_df.empty else 0,
        "date_range": (
            [str(out_df["ex_date"].min()), str(out_df["ex_date"].max())]
            if not out_df.empty
            else [None, None]
        ),
        "by_action_type": by_action_type,
        "failures_count": len(failures),
        "failures": failures,
        "adjustment_check": adj_summary,
        "crawl_seconds": round(monotonic() - t0, 1),
    }

    aud_path.parent.mkdir(parents=True, exist_ok=True)
    aud_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Crawl CafeF corporate actions and verify OHLCV adj_close adjustments."
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Incremental daily update: only tickers with events in the last --lookback-days plus new pages, merged into existing CSV.",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=30,
        help="Recent-event window in calendar days for --incremental (default: 30).",
    )
    parser.add_argument(
        "--all-tickers",
        action="store_true",
        help="With --incremental: sweep page 1 (+ new pages) across all universe tickers.",
    )
    parser.add_argument("--as-of", default=None, help="Reference date YYYY-MM-DD for --incremental (default: today).")
    parser.add_argument("--since", default="2018-01-01", help="Earliest ex_date YYYY-MM-DD (default: 2018-01-01)")
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE_PATH), help="Universe CSV with `ticker` column.")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="Output corporate_actions.csv path.")
    parser.add_argument("--bronze-dir", default=str(DEFAULT_BRONZE_DIR), help="Resume-safe raw HTML cache directory.")
    parser.add_argument("--audit", default=str(DEFAULT_AUDIT_PATH), help="Output audit JSON path.")
    parser.add_argument("--ohlcv", default=str(DEFAULT_OHLCV_PATH), help="OHLCV CSV(.gz) path for adjustment check.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config/data_sources.yml.")
    parser.add_argument("--max-rps", type=float, default=None, help="Override max req/s (capped at 1.0).")
    parser.add_argument("--max-pages", type=int, default=None, help="Max CafeF pages per ticker.")
    parser.add_argument("--resume", action="store_true", help="Reuse cached bronze HTML pages when present.")
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="Force live refetch.")
    parser.set_defaults(resume=True)
    parser.add_argument("--use-cache", action="store_true", help="Rebuild strictly from bronze cache (no HTTP).")
    parser.add_argument("--only", nargs="*", default=None, help="Restrict crawl to specific ticker(s).")
    args = parser.parse_args(argv)

    if args.incremental:
        summary = crawl_corporate_actions_incremental(
            tickers=args.only,
            as_of=date.fromisoformat(args.as_of) if args.as_of else None,
            lookback_days=args.lookback_days,
            all_tickers=args.all_tickers,
            since=args.since,
            universe_path=args.universe,
            output_path=args.output,
            bronze_dir=args.bronze_dir,
            audit_path=args.audit,
            ohlcv_path=args.ohlcv,
            config_path=args.config,
            max_rps=args.max_rps,
            max_pages=args.max_pages,
        )
    else:
        summary = crawl_corporate_actions(
            tickers=args.only,
            since=args.since,
            universe_path=args.universe,
            output_path=args.output,
            bronze_dir=args.bronze_dir,
            audit_path=args.audit,
            ohlcv_path=args.ohlcv,
            config_path=args.config,
            max_rps=args.max_rps,
            max_pages=args.max_pages,
            resume=args.resume,
            use_cache=args.use_cache,
        )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

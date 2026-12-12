"""Full-market HOSE + HNX universe history and monthly-partitioned OHLCV ingestion (Task 4).

Design & invariants:
  - Reuses fetch/normalize/validate/splice/EOD-cutoff logic directly from
    `ingestion/crawl_expanded_universe.py` and `ingestion/update_ohlcv_incremental.py` (no copy).
  - Polite crawling: strict <= 1.0 req/s per host with exponential backoff retries.
  - Universe history (`data/full_market/universe_history.csv`):
      columns: ticker, exchange, valid_from, valid_to, source
      Tracks listing venue intervals per `(ticker, exchange)` so exchange transfers tag each
      date with its valid exchange and tickers moved to UPCoM/delisted stop at `valid_to`.
  - Monthly-partitioned Parquet (`data/full_market/year=YYYY/month=MM.parquet`):
      Stores the canonical `vn_market_ohlcv.csv.gz` columns plus `source_url` and `fetched_at`.
      Atomic writes (`tmp` + `os.replace`) and byte-identical idempotency on same-day re-runs;
      daily updates rewrite only the current month unless a corporate action rescales history.
  - Sharded, resumable backfill (`--backfill --shard-index I --shard-count N --shard-out DIR`)
    plus deterministic merge (`--merge-shards DIR ...`) for GitHub Actions matrix runs.

CLI examples:
  python -m ingestion.full_market --build-universe --from-phase0
  python -m ingestion.full_market --backfill --start 2020-01-01 --max-seconds 6600
  python -m ingestion.full_market --backfill --shard-index 0 --shard-count 3 --shard-out artifacts/shard_0
  python -m ingestion.full_market --merge-shards artifacts/shard_0 artifacts/shard_1 artifacts/shard_2
  python -m ingestion.full_market --daily
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit
import warnings

from bs4 import BeautifulSoup
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ingestion.crawl_expanded_universe import (  # noqa: E402
    OUTPUT_COLUMNS,
    RateLimiter,
    Symbol,
    band_audit,
    fetch_symbol_raw,
    process_symbol,
)
from ingestion.sources.cafef import CafeFSource  # noqa: E402
from ingestion.sources.fallback_api import FallbackAPISource  # noqa: E402
from ingestion.update_ohlcv_incremental import (  # noqa: E402
    last_completed_session_date,
    merge_ticker,
)
from risk.config import load_risk_config, load_universe_config  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = _REPO_ROOT / "data" / "full_market"
DEFAULT_UNIVERSE_HISTORY_PATH = DEFAULT_DATA_DIR / "universe_history.csv"
DEFAULT_PHASE0_UNIVERSE_PATH = _REPO_ROOT / "docs" / "phase0" / "full_market_universe.csv"
DEFAULT_EXPANDED_OHLCV_PATH = _REPO_ROOT / "data" / "vn_market_ohlcv.csv.gz"
DEFAULT_EXPANDED_QUARANTINE_PATH = _REPO_ROOT / "data" / "vn_market_ohlcv_quarantine.csv"
DEFAULT_AUDIT_PATH = _REPO_ROOT / "data" / "full_market_audit.json"
DEFAULT_QUARANTINE_PATH = _REPO_ROOT / "data" / "full_market_quarantine.csv"
DEFAULT_BRONZE_DIR = _REPO_ROOT / "data" / "bronze_full_market"

HSX_LISTED_STOCKS_URL = "https://api.hsx.vn/l/api/v1/1/securities/stock"
HNX_LISTED_LANDING_URL = "https://hnx.vn/vi-vn/co-phieu-etfs/chung-khoan-ny.html"
HNX_LISTED_STOCKS_URL = "https://hnx.vn/ModuleIssuer/List/ListSearch_Datas"

UNIVERSE_HISTORY_COLUMNS: List[str] = [
    "ticker",
    "exchange",
    "valid_from",
    "valid_to",
    "source",
]

PARQUET_COLUMNS: List[str] = list(OUTPUT_COLUMNS) + ["source_url", "fetched_at"]

PARQUET_SCHEMA = pa.schema(
    [
        ("date", pa.string()),
        ("ticker", pa.string()),
        ("exchange", pa.string()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("adj_close", pa.float64()),
        ("volume", pa.int64()),
        ("value_vnd", pa.int64()),
        ("source", pa.string()),
        ("source_url", pa.string()),
        ("fetched_at", pa.string()),
    ]
)

_COMPARE_VALUE_COLS: Tuple[str, ...] = (
    "exchange",
    "open",
    "high",
    "low",
    "close",
    "adj_close",
    "volume",
    "value_vnd",
    "source",
    "source_url",
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{2,5}$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_date(val: date | datetime | str) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val).strip()[:10])


def _parse_optional_date(val: Any) -> Optional[date]:
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    s = str(val).strip()
    if not s or s.lower() == "nan":
        return None
    return date.fromisoformat(s[:10])


def _source_url_for(source: str) -> str:
    s = str(source or "").strip().lower()
    if s.startswith("vndirect"):
        return FallbackAPISource.BASE_URL
    return CafeFSource.BASE_URL


def _atomic_write_bytes(target: Path, payload: bytes) -> bool:
    """Write `payload` atomically to `target`. Returns False if `target` was already byte-identical."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.read_bytes() == payload:
        return False
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(payload)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return True


def _atomic_write_text(target: Path, text: str) -> bool:
    return _atomic_write_bytes(target, text.encode("utf-8"))


# ---------------------------------------------------------------------------
# Per-host rate limiter (strictly <= 1.0 req/s per host; compatible with RateLimiter)
# ---------------------------------------------------------------------------
class PerHostRateLimiter(RateLimiter):
    """Thread-safe rate limiter enforcing <= 1.0 req/s independently per host."""

    def __init__(
        self,
        max_rps: float = 1.0,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        effective_rps = min(max(float(max_rps), 0.1), 1.0)
        super().__init__(effective_rps)
        self._monotonic = monotonic
        self._sleep = sleep
        self._next_by_host: Dict[str, float] = {}

    def wait_for_url(self, url: str) -> None:
        host = (urlsplit(str(url or "")).netloc or "default").lower()
        with self._lock:
            now = self._monotonic()
            next_at = self._next_by_host.get(host, 0.0)
            wait = next_at - now
            self._next_by_host[host] = max(now, next_at) + self.min_interval
        if wait > 0:
            self._sleep(wait)

    def wrap(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        def limited(*args: Any, **kwargs: Any) -> Any:
            url = str(args[0]) if args else str(kwargs.get("url", ""))
            self.wait_for_url(url)
            return fn(*args, **kwargs)

        return limited


# ---------------------------------------------------------------------------
# Deterministic shard assignment
# ---------------------------------------------------------------------------
def assign_shards(tickers: Sequence[str], shard_count: int) -> Dict[int, List[str]]:
    """Deterministically partition unique tickers across `shard_count` balanced shards."""
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}")
    unique_sorted = sorted({str(t).strip().upper() for t in tickers if str(t).strip()})
    shards: Dict[int, List[str]] = {i: [] for i in range(shard_count)}
    for idx, tk in enumerate(unique_sorted):
        shards[idx % shard_count].append(tk)
    return shards


def tickers_for_shard(tickers: Sequence[str], shard_index: int, shard_count: int) -> List[str]:
    """Return the deterministic ticker list assigned to `shard_index` of `shard_count`."""
    if shard_index < 0 or shard_index >= shard_count:
        raise ValueError(f"shard_index {shard_index} out of range for shard_count {shard_count}")
    return assign_shards(tickers, shard_count)[shard_index]


# ---------------------------------------------------------------------------
# Universe history (ticker, exchange, valid_from, valid_to, source)
# ---------------------------------------------------------------------------
def _ts_to_iso(ts: Any) -> str:
    if ts is None:
        return ""
    try:
        v = int(ts)
        if v <= 0:
            return ""
        return datetime.fromtimestamp(v, tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return ""


def _dmy_to_iso(text: str) -> str:
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", (text or "").strip())
    if not m:
        return ""
    return f"{int(m.group(3)):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"


def parse_hsx_listed_payload(payload: Any) -> pd.DataFrame:
    """Parse `api.hsx.vn/l/api/v1/1/securities/stock` JSON into current HOSE listings."""
    items = payload if isinstance(payload, list) else (payload.get("data") or [] if isinstance(payload, dict) else [])
    rows: List[Dict[str, str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        tk = str(it.get("code") or "").strip().upper()
        if not tk or not _TICKER_RE.fullmatch(tk):
            continue
        ftd = _ts_to_iso(it.get("ftdate") or it.get("listDate"))
        rows.append(
            {
                "ticker": tk,
                "exchange": "HOSE",
                "first_trade_date": ftd,
                "source": HSX_LISTED_STOCKS_URL,
            }
        )
    if not rows:
        return pd.DataFrame(columns=["ticker", "exchange", "first_trade_date", "source"])
    return (
        pd.DataFrame(rows)
        .drop_duplicates(subset=["ticker"], keep="first")
        .sort_values("ticker")
        .reset_index(drop=True)
    )


def parse_hnx_listed_payload(payload: Any) -> pd.DataFrame:
    """Parse `hnx.vn/ModuleIssuer/List/ListSearch_Datas` JSON-wrapped HTML table into HNX listings."""
    html = payload.get("Content", "") if isinstance(payload, dict) else str(payload or "")
    soup = BeautifulSoup(html, "html.parser")
    rows: List[Dict[str, str]] = []
    for tr in soup.select("table#_tableDatas tbody tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) < 5:
            continue
        tk = tds[1].strip().upper()
        if not _TICKER_RE.fullmatch(tk):
            continue
        ftd = _dmy_to_iso(tds[4])
        rows.append(
            {
                "ticker": tk,
                "exchange": "HNX",
                "first_trade_date": ftd,
                "source": HNX_LISTED_STOCKS_URL,
            }
        )
    if not rows:
        return pd.DataFrame(columns=["ticker", "exchange", "first_trade_date", "source"])
    return (
        pd.DataFrame(rows)
        .drop_duplicates(subset=["ticker"], keep="first")
        .sort_values("ticker")
        .reset_index(drop=True)
    )


def fetch_current_listed_universe(
    *,
    session: Optional[requests.Session] = None,
    limiter: Optional[PerHostRateLimiter] = None,
    timeout_s: float = 25.0,
    max_retries: int = 3,
    backoff_base_s: float = 1.5,
    sleep: Callable[[float], None] = time.sleep,
) -> pd.DataFrame:
    """Fetch live currently listed HOSE + HNX common stocks at <= 1 req/s per host."""
    sess = session or requests.Session()
    lim = limiter or PerHostRateLimiter(1.0)
    frames: List[pd.DataFrame] = []

    # 1. HOSE official stock directory (paginated or full list)
    hsx_headers = {
        "User-Agent": _BROWSER_UA,
        "Origin": "https://www.hsx.vn",
        "Referer": "https://www.hsx.vn/",
        "Accept": "application/json, text/plain, */*",
    }
    hsx_items: List[Dict[str, Any]] = []
    page = 1
    while True:
        params = {"pageIndex": page, "pageSize": 500}
        payload: Any = None
        for attempt in range(max_retries):
            lim.wait_for_url(HSX_LISTED_STOCKS_URL)
            try:
                resp = sess.get(HSX_LISTED_STOCKS_URL, params=params, headers=hsx_headers, timeout=timeout_s)
                resp.raise_for_status()
                payload = resp.json()
                break
            except (requests.RequestException, ValueError):
                if attempt == max_retries - 1:
                    raise
                sleep(backoff_base_s * (2 ** attempt))
        if isinstance(payload, list):
            hsx_items.extend(payload)
            break
        batch = (payload or {}).get("data") or []
        if isinstance(batch, dict):
            batch = batch.get("list") or batch.get("items") or []
        if not batch:
            break
        hsx_items.extend(batch)
        if len(batch) < 500:
            break
        page += 1
    frames.append(parse_hsx_listed_payload(hsx_items))

    # 2. HNX official listed stocks (requires session cookie; refresh once on 401/403 per Review Focus 3)
    hnx_headers = {
        "User-Agent": _BROWSER_UA,
        "Referer": HNX_LISTED_LANDING_URL,
        "X-Requested-With": "XMLHttpRequest",
    }

    def _bootstrap_hnx_cookie() -> None:
        lim.wait_for_url(HNX_LISTED_LANDING_URL)
        sess.get(HNX_LISTED_LANDING_URL, headers={"User-Agent": _BROWSER_UA}, timeout=timeout_s)

    _bootstrap_hnx_cookie()
    cookie_refreshed = False
    hnx_payload: Any = None
    form = {
        "p_keysearch": "",
        "p_floor_code": "LIS",
        "p_currentpage": 1,
        "p_record_on_page": 1000,
        "p_order_by": "",
    }
    for attempt in range(max_retries):
        lim.wait_for_url(HNX_LISTED_STOCKS_URL)
        try:
            resp = sess.post(HNX_LISTED_STOCKS_URL, data=form, headers=hnx_headers, timeout=timeout_s)
            if resp.status_code in (401, 403):
                if not cookie_refreshed:
                    cookie_refreshed = True
                    _bootstrap_hnx_cookie()
                    continue
                warnings.warn(f"HNX listed stocks endpoint returned HTTP {resp.status_code} after cookie refresh")
                break
            resp.raise_for_status()
            hnx_payload = resp.json()
            break
        except (requests.RequestException, ValueError):
            if attempt == max_retries - 1:
                warnings.warn("HNX listed stocks fetch failed after retries")
                break
            sleep(backoff_base_s * (2 ** attempt))
    if hnx_payload is not None:
        frames.append(parse_hnx_listed_payload(hnx_payload))

    out = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(
        columns=["ticker", "exchange", "first_trade_date", "source"]
    )
    return out.drop_duplicates(subset=["ticker"], keep="first").sort_values(["exchange", "ticker"]).reset_index(drop=True)


def normalize_universe_history(df: pd.DataFrame) -> pd.DataFrame:
    """Validate and sort a universe_history DataFrame into canonical columns."""
    if df.empty:
        return pd.DataFrame(columns=UNIVERSE_HISTORY_COLUMNS)
    out = df.copy()
    for col in UNIVERSE_HISTORY_COLUMNS:
        if col not in out.columns:
            out[col] = ""
    out = out[UNIVERSE_HISTORY_COLUMNS].copy()
    out["ticker"] = out["ticker"].astype(str).str.strip().str.upper()
    out["exchange"] = out["exchange"].astype(str).str.strip().str.upper()
    out["valid_from"] = out["valid_from"].fillna("").astype(str).str.strip().replace("nan", "")
    out["valid_to"] = out["valid_to"].fillna("").astype(str).str.strip().replace("nan", "")
    out["source"] = out["source"].fillna("").astype(str).str.strip()
    out = out.loc[out["ticker"] != ""]
    out = out.drop_duplicates(subset=["ticker", "exchange", "valid_from"], keep="last")
    return out.sort_values(["ticker", "valid_from", "exchange"]).reset_index(drop=True)


def load_universe_history(path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH) -> pd.DataFrame:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Universe history file not found: {p}")
    df = pd.read_csv(p, dtype=str).fillna("")
    return normalize_universe_history(df)


def save_universe_history(df: pd.DataFrame, path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH) -> Path:
    p = Path(path)
    norm = normalize_universe_history(df)
    _atomic_write_text(p, norm.to_csv(index=False))
    return p


def seed_universe_history_from_phase0(
    phase0_csv: Path | str = DEFAULT_PHASE0_UNIVERSE_PATH,
    output_path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH,
) -> pd.DataFrame:
    """Seed `data/full_market/universe_history.csv` from `docs/phase0/full_market_universe.csv`."""
    raw = pd.read_csv(phase0_csv, dtype=str).fillna("")
    uni = pd.DataFrame(
        {
            "ticker": raw["ticker"].str.strip().str.upper(),
            "exchange": raw["exchange"].str.strip().str.upper(),
            "valid_from": raw["first_trade_date"].str.strip(),
            "valid_to": "",
            "source": raw["source"].str.strip(),
        }
    )
    uni = normalize_universe_history(uni)
    save_universe_history(uni, output_path)
    return uni


def reconcile_universe_history(
    existing: pd.DataFrame,
    current_listed: pd.DataFrame,
    *,
    as_of: date,
) -> pd.DataFrame:
    """Update `universe_history` with exchange transfers, delistings/UPCoM exits, and new IPOs."""
    base = normalize_universe_history(existing) if not existing.empty else pd.DataFrame(columns=UNIVERSE_HISTORY_COLUMNS)
    cur = current_listed.copy()
    if not cur.empty:
        cur["ticker"] = cur["ticker"].astype(str).str.strip().str.upper()
        cur["exchange"] = cur["exchange"].astype(str).str.strip().str.upper()
        cur["first_trade_date"] = cur.get("first_trade_date", pd.Series("", index=cur.index)).fillna("").astype(str).str.strip()
        cur["source"] = cur.get("source", pd.Series("", index=cur.index)).fillna("").astype(str).str.strip()
    cur_map: Dict[str, Dict[str, str]] = {
        str(r["ticker"]): {
            "exchange": str(r["exchange"]),
            "first_trade_date": str(r["first_trade_date"]),
            "source": str(r["source"]),
        }
        for _, r in cur.iterrows()
    }

    prev_day = as_of - timedelta(days=1)
    rows: List[Dict[str, str]] = []
    open_active: set[Tuple[str, str]] = set()

    for _, r in base.iterrows():
        rec = {c: str(r[c]) for c in UNIVERSE_HISTORY_COLUMNS}
        if rec["valid_to"] != "":
            rows.append(rec)
            continue

        tk = rec["ticker"]
        ex = rec["exchange"]
        vf_date = _parse_optional_date(rec["valid_from"])
        live = cur_map.get(tk)

        if live is None:
            # Ticker disappeared from HOSE+HNX (delisted or moved to UPCoM): close interval at prev_day
            close_d = max(prev_day, vf_date) if vf_date is not None else prev_day
            rec["valid_to"] = close_d.isoformat()
            rows.append(rec)
        elif live["exchange"] == ex:
            rows.append(rec)
            open_active.add((tk, ex))
        else:
            # Exchange transfer (e.g. HNX -> HOSE): close old exchange and open new exchange
            new_vf = _parse_optional_date(live["first_trade_date"]) or as_of
            close_d = min(new_vf - timedelta(days=1), prev_day)
            if vf_date is not None and close_d < vf_date:
                close_d = vf_date
            rec["valid_to"] = close_d.isoformat()
            rows.append(rec)
            rows.append(
                {
                    "ticker": tk,
                    "exchange": live["exchange"],
                    "valid_from": new_vf.isoformat(),
                    "valid_to": "",
                    "source": live["source"],
                }
            )
            open_active.add((tk, live["exchange"]))

    for tk, live in cur_map.items():
        if (tk, live["exchange"]) not in open_active:
            new_vf = live["first_trade_date"] or as_of.isoformat()
            rows.append(
                {
                    "ticker": tk,
                    "exchange": live["exchange"],
                    "valid_from": new_vf,
                    "valid_to": "",
                    "source": live["source"],
                }
            )

    return normalize_universe_history(pd.DataFrame(rows, columns=UNIVERSE_HISTORY_COLUMNS))


def ticker_valid_intervals(
    universe_df: pd.DataFrame, ticker: str
) -> List[Tuple[str, Optional[date], Optional[date]]]:
    """Return sorted `(exchange, valid_from, valid_to)` intervals for `ticker`."""
    tk = str(ticker).strip().upper()
    sub = universe_df.loc[universe_df["ticker"] == tk]
    intervals: List[Tuple[str, Optional[date], Optional[date]]] = []
    for _, r in sub.iterrows():
        intervals.append(
            (
                str(r["exchange"]).strip().upper(),
                _parse_optional_date(r["valid_from"]),
                _parse_optional_date(r["valid_to"]),
            )
        )
    intervals.sort(key=lambda item: (item[1] or date.min, item[2] or date.max, item[0]))
    return intervals


def effective_fetch_bounds(
    intervals: Sequence[Tuple[str, Optional[date], Optional[date]]],
    start: date,
    end: date,
) -> Optional[Tuple[date, date]]:
    """Clamp `[start, end]` to the span covered by a ticker's valid listing intervals."""
    if not intervals:
        return None
    if any(vf is None for _, vf, _ in intervals):
        eff_start = start
    else:
        eff_start = max(start, min(vf for _, vf, _ in intervals if vf is not None))
    if any(vt is None for _, _, vt in intervals):
        eff_end = end
    else:
        eff_end = min(end, max(vt for _, _, vt in intervals if vt is not None))
    if eff_start > eff_end:
        return None
    return eff_start, eff_end


def apply_universe_validity(
    df: pd.DataFrame,
    intervals: Sequence[Tuple[str, Optional[date], Optional[date]]],
) -> pd.DataFrame:
    """Filter rows to valid listing intervals and tag each date with its valid exchange (Review Focus 4)."""
    if df.empty or not intervals:
        return df.iloc[0:0].copy()

    out = df.copy()
    dates = pd.to_datetime(out["date"]).dt.date
    assigned = pd.Series(pd.NA, index=out.index, dtype="object")

    # Apply intervals in chronological order so later `valid_from` wins on any boundary overlap
    for exchange, vf, vt in sorted(intervals, key=lambda x: (x[1] or date.min, x[2] or date.max)):
        mask = pd.Series(True, index=out.index)
        if vf is not None:
            mask &= dates >= vf
        if vt is not None:
            mask &= dates <= vt
        assigned.loc[mask] = exchange

    keep = assigned.notna()
    out = out.loc[keep].copy()
    out["exchange"] = assigned.loc[keep].astype(str)
    return out.reset_index(drop=True)


# ---------------------------------------------------------------------------
# Monthly-partitioned Parquet I/O (year=YYYY/month=MM.parquet)
# ---------------------------------------------------------------------------
def partition_path(data_dir: Path | str, year: int, month: int) -> Path:
    return Path(data_dir) / f"year={year:04d}" / f"month={month:02d}.parquet"


def iter_partition_paths(data_dir: Path | str) -> List[Tuple[int, int, Path]]:
    root = Path(data_dir)
    if not root.exists():
        return []
    found: List[Tuple[int, int, Path]] = []
    for p in sorted(root.glob("year=*/month=*.parquet")):
        ym = re.fullmatch(r"year=(\d{4})", p.parent.name)
        mm = re.fullmatch(r"month=(\d{2})\.parquet", p.name)
        if ym and mm:
            found.append((int(ym.group(1)), int(mm.group(1)), p))
    return sorted(found, key=lambda item: (item[0], item[1]))


def _normalize_for_parquet(df: pd.DataFrame, fetched_at: str) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=PARQUET_COLUMNS)
    out = df.copy()
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    out["ticker"] = out["ticker"].astype(str).str.strip().str.upper()
    out["exchange"] = out["exchange"].astype(str).str.strip().str.upper()
    for col in ("open", "high", "low", "close", "adj_close"):
        out[col] = pd.to_numeric(out[col], errors="coerce").astype("float64")
    out["volume"] = pd.to_numeric(out["volume"], errors="coerce").fillna(0).round(0).astype("int64")
    out["value_vnd"] = pd.to_numeric(out["value_vnd"], errors="coerce").fillna(0).round(0).astype("int64")
    out["source"] = out["source"].astype(str).str.strip()
    if "source_url" not in out.columns:
        out["source_url"] = out["source"].map(_source_url_for)
    else:
        missing_url = out["source_url"].isna() | (out["source_url"].astype(str).str.strip() == "")
        out.loc[missing_url, "source_url"] = out.loc[missing_url, "source"].map(_source_url_for)
        out["source_url"] = out["source_url"].astype(str)
    if "fetched_at" not in out.columns:
        out["fetched_at"] = fetched_at
    else:
        missing_fa = out["fetched_at"].isna() | (out["fetched_at"].astype(str).str.strip() == "")
        out.loc[missing_fa, "fetched_at"] = fetched_at
        out["fetched_at"] = out["fetched_at"].astype(str)
    return out[PARQUET_COLUMNS]


def _serialize_parquet_bytes(df: pd.DataFrame) -> bytes:
    ordered = (
        df[PARQUET_COLUMNS]
        .drop_duplicates(subset=["ticker", "date"], keep="last")
        .sort_values(["ticker", "date"], kind="mergesort")
        .reset_index(drop=True)
    )
    table = pa.Table.from_pandas(ordered, schema=PARQUET_SCHEMA, preserve_index=False, safe=False)
    sink = pa.BufferOutputStream()
    pq.write_table(
        table,
        sink,
        compression="zstd",
        compression_level=3,
        use_dictionary=True,
        write_statistics=True,
    )
    return sink.getvalue().to_pybytes()


def _merge_partition_frames(
    existing: pd.DataFrame,
    incoming: pd.DataFrame,
    *,
    replace_tickers: Optional[set[str]] = None,
) -> pd.DataFrame:
    """Merge `incoming` into `existing` while preserving `fetched_at` on unchanged rows."""
    if existing.empty:
        return incoming.drop_duplicates(subset=["ticker", "date"], keep="last").reset_index(drop=True)
    if incoming.empty:
        if replace_tickers:
            return existing.loc[~existing["ticker"].isin(replace_tickers)].reset_index(drop=True)
        return existing.reset_index(drop=True)

    # Preserve existing fetched_at when a (ticker, date) row's canonical values did not change
    inc = incoming.drop_duplicates(subset=["ticker", "date"], keep="last").copy()
    ext_keyed = existing.drop_duplicates(subset=["ticker", "date"], keep="last").set_index(["ticker", "date"])
    inc_keyed = inc.set_index(["ticker", "date"])
    shared = inc_keyed.index.intersection(ext_keyed.index)
    if len(shared) > 0:
        same = pd.Series(True, index=shared)
        for col in _COMPARE_VALUE_COLS:
            a = ext_keyed.loc[shared, col]
            b = inc_keyed.loc[shared, col]
            if col in ("open", "high", "low", "close", "adj_close"):
                same &= np.isclose(a.to_numpy(dtype=float), b.to_numpy(dtype=float), rtol=0.0, atol=1e-9, equal_nan=True)
            else:
                same &= a.to_numpy() == b.to_numpy()
        unchanged_idx = shared[same.to_numpy()]
        if len(unchanged_idx) > 0:
            inc_keyed.loc[unchanged_idx, "fetched_at"] = ext_keyed.loc[unchanged_idx, "fetched_at"]
    inc = inc_keyed.reset_index()

    base = existing
    if replace_tickers:
        base = existing.loc[~existing["ticker"].isin(replace_tickers)]

    combined = pd.concat([base[PARQUET_COLUMNS], inc[PARQUET_COLUMNS]], ignore_index=True)
    combined = (
        combined.drop_duplicates(subset=["ticker", "date"], keep="last")
        .sort_values(["ticker", "date"], kind="mergesort")
        .reset_index(drop=True)
    )
    return combined


def write_monthly_partitions(
    df: pd.DataFrame,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    fetched_at: Optional[str] = None,
    merge: bool = True,
    replace_tickers: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Write rows atomically into `year=YYYY/month=MM.parquet` partitions (byte-identical if unchanged)."""
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    fa = fetched_at or _iso_utc(_utc_now())
    rep_set = {str(t).strip().upper() for t in replace_tickers} if replace_tickers else None

    if df.empty:
        return {"partitions_written": [], "partitions_unchanged": [], "rows_written": 0}

    norm = _normalize_for_parquet(df, fa)
    norm = norm.assign(_year=norm["date"].str.slice(0, 4).astype(int), _month=norm["date"].str.slice(5, 7).astype(int))

    written: List[str] = []
    unchanged: List[str] = []
    total_rows = 0

    for (yr, mo), part in norm.groupby(["_year", "_month"], sort=True):
        target = partition_path(root, int(yr), int(mo))
        incoming = part[PARQUET_COLUMNS].reset_index(drop=True)
        if merge and target.exists():
            existing = pq.read_table(target).to_pandas()
            existing = _normalize_for_parquet(existing, fa)
            final_df = _merge_partition_frames(existing, incoming, replace_tickers=rep_set)
        else:
            final_df = incoming

        payload = _serialize_parquet_bytes(final_df)
        rel = target.relative_to(root).as_posix()
        if _atomic_write_bytes(target, payload):
            written.append(rel)
        else:
            unchanged.append(rel)
        total_rows += len(incoming)

    return {
        "partitions_written": written,
        "partitions_unchanged": unchanged,
        "rows_written": total_rows,
    }


def load_full_market(
    start: date | datetime | str,
    end: date | datetime | str,
    *,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    include_provenance: bool = False,
    tickers: Optional[Sequence[str]] = None,
) -> pd.DataFrame:
    """Load full-market OHLCV for `[start, end]` with the exact columns of `data/vn_market_ohlcv.csv.gz`."""
    start_d = _to_date(start)
    end_d = _to_date(end)
    cols = PARQUET_COLUMNS if include_provenance else list(OUTPUT_COLUMNS)
    if start_d > end_d:
        return _empty_ohlcv_frame(cols)

    start_ym = (start_d.year, start_d.month)
    end_ym = (end_d.year, end_d.month)
    start_iso = start_d.isoformat()
    end_iso = end_d.isoformat()
    ticker_set = {str(t).strip().upper() for t in tickers} if tickers else None

    frames: List[pd.DataFrame] = []
    for yr, mo, path in iter_partition_paths(data_dir):
        if (yr, mo) < start_ym or (yr, mo) > end_ym:
            continue
        tbl = pq.read_table(path, columns=cols)
        part = tbl.to_pandas()
        if part.empty:
            continue
        mask = (part["date"] >= start_iso) & (part["date"] <= end_iso)
        if ticker_set is not None:
            mask &= part["ticker"].isin(ticker_set)
        sub = part.loc[mask]
        if not sub.empty:
            frames.append(sub)

    if not frames:
        return _empty_ohlcv_frame(cols)

    out = pd.concat(frames, ignore_index=True)[cols]
    out["date"] = pd.to_datetime(out["date"]).dt.normalize()
    out["ticker"] = out["ticker"].astype(str).str.upper()
    out["volume"] = out["volume"].astype("int64")
    out["value_vnd"] = out["value_vnd"].astype("int64")
    return out.sort_values(["ticker", "date"], kind="mergesort").reset_index(drop=True)


def _empty_ohlcv_frame(cols: Sequence[str]) -> pd.DataFrame:
    dtypes: Dict[str, str] = {
        "date": "datetime64[ns]",
        "ticker": "object",
        "exchange": "object",
        "open": "float64",
        "high": "float64",
        "low": "float64",
        "close": "float64",
        "adj_close": "float64",
        "volume": "int64",
        "value_vnd": "int64",
        "source": "object",
        "source_url": "object",
        "fetched_at": "object",
    }
    return pd.DataFrame({c: pd.Series(dtype=dtypes.get(c, "object")) for c in cols})


# ---------------------------------------------------------------------------
# Resume detection & audit computation
# ---------------------------------------------------------------------------
def _scan_partition_ticker_stats(data_dir: Path) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    """Scan all committed parquet partitions on disk for exact ticker stats, partition sizes, and sources."""
    per_ticker: Dict[str, Dict[str, Any]] = {}
    partitions_meta: List[Dict[str, Any]] = []
    rows_by_source: Dict[str, int] = {}

    for yr, mo, path in iter_partition_paths(data_dir):
        size_bytes = path.stat().st_size
        tbl = pq.read_table(path, columns=["date", "ticker", "exchange", "source", "volume"])
        pdf = tbl.to_pandas()
        rel = path.relative_to(data_dir).as_posix()
        partitions_meta.append(
            {
                "path": rel,
                "year": yr,
                "month": mo,
                "rows": int(len(pdf)),
                "bytes": int(size_bytes),
                "size_mb": round(size_bytes / (1024.0 * 1024.0), 4),
            }
        )
        if pdf.empty:
            continue
        for src, cnt in pdf["source"].value_counts().items():
            rows_by_source[str(src)] = rows_by_source.get(str(src), 0) + int(cnt)

        grouped = pdf.groupby("ticker", sort=False).agg(
            rows=("date", "size"),
            min_date=("date", "min"),
            max_date=("date", "max"),
            zero_vol=("volume", lambda s: int((s <= 0).sum())),
            last_exchange=("exchange", "last"),
        )
        for tk, r in grouped.iterrows():
            tk_s = str(tk)
            cur = per_ticker.get(tk_s)
            if cur is None:
                per_ticker[tk_s] = {
                    "exchange": str(r["last_exchange"]),
                    "valid_sessions": int(r["rows"]),
                    "first_date": str(r["min_date"]),
                    "last_date": str(r["max_date"]),
                    "zero_volume_sessions": int(r["zero_vol"]),
                }
            else:
                cur["valid_sessions"] += int(r["rows"])
                cur["zero_volume_sessions"] += int(r["zero_vol"])
                if str(r["min_date"]) < cur["first_date"]:
                    cur["first_date"] = str(r["min_date"])
                if str(r["max_date"]) >= cur["last_date"]:
                    cur["last_date"] = str(r["max_date"])
                    cur["exchange"] = str(r["last_exchange"])

    return per_ticker, partitions_meta, rows_by_source


def completed_tickers_from_state(
    universe_df: pd.DataFrame,
    start: date,
    end: date,
    *,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    audit_path: Optional[Path | str] = DEFAULT_AUDIT_PATH,
) -> set[str]:
    """Return tickers already complete in `data_dir` for `[start, end]` so runs resume cleanly."""
    part_stats, _, _ = _scan_partition_ticker_stats(Path(data_dir))
    existing_audit_tickers: Dict[str, Any] = {}
    if audit_path is not None and Path(audit_path).exists():
        try:
            raw_audit = json.loads(Path(audit_path).read_text(encoding="utf-8"))
            existing_audit_tickers = raw_audit.get("per_ticker") or {}
        except (OSError, ValueError):
            existing_audit_tickers = {}

    done: set[str] = set()
    for tk in universe_df["ticker"].unique():
        tk_s = str(tk)
        intervals = ticker_valid_intervals(universe_df, tk_s)
        bounds = effective_fetch_bounds(intervals, start, end)
        if bounds is None:
            done.add(tk_s)
            continue
        eff_start, eff_end = bounds

        pinfo = part_stats.get(tk_s)
        if not pinfo or pinfo["valid_sessions"] <= 0:
            continue

        # 1. Exact audit confirmation (handles halted stocks with early last_date honestly)
        ainfo = existing_audit_tickers.get(tk_s)
        if isinstance(ainfo, dict) and ainfo.get("backfill_complete") is True:
            req_range = ainfo.get("backfill_requested_range") or []
            if len(req_range) == 2:
                r0 = _parse_optional_date(req_range[0])
                r1 = _parse_optional_date(req_range[1])
                if r0 is not None and r1 is not None and r0 <= eff_start and r1 >= eff_end - timedelta(days=7):
                    if pinfo["valid_sessions"] >= int(ainfo.get("valid_sessions", 0)):
                        done.add(tk_s)
                        continue

        # 2. Crash-recovery fallback straight from parquet partition coverage
        min_d = _parse_optional_date(pinfo["first_date"])
        max_d = _parse_optional_date(pinfo["last_date"])
        if min_d is not None and max_d is not None:
            if min_d <= eff_start + timedelta(days=14) and max_d >= eff_end - timedelta(days=7):
                done.add(tk_s)

    return done


def _load_quarantine_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except (OSError, pd.errors.EmptyDataError):
        return pd.DataFrame()


def _save_quarantine_csv(frames: Sequence[pd.DataFrame], path: Path) -> pd.DataFrame:
    non_empty = [f for f in frames if f is not None and not f.empty]
    if not non_empty:
        return pd.DataFrame()
    q = pd.concat(non_empty, ignore_index=True)
    if "date" in q.columns:
        q["date"] = pd.to_datetime(q["date"]).dt.strftime("%Y-%m-%d")
    dedup_cols = [c for c in ("date", "ticker", "source", "reason") if c in q.columns]
    if dedup_cols:
        q = q.drop_duplicates(subset=dedup_cols, keep="last")
    sort_cols = [c for c in ("ticker", "date", "source", "reason") if c in q.columns]
    if sort_cols:
        q = q.sort_values(sort_cols, kind="mergesort").reset_index(drop=True)
    _atomic_write_text(path, q.to_csv(index=False))
    return q


def rebuild_audit(
    *,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    universe_path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    quarantine_path: Path | str = DEFAULT_QUARANTINE_PATH,
    requested_range: Optional[Tuple[str, str]] = None,
    extra_per_ticker: Optional[Dict[str, Dict[str, Any]]] = None,
    clock: Callable[[], datetime] = _utc_now,
) -> Dict[str, Any]:
    """Rebuild `data/full_market_audit.json` directly from committed parquets + quarantine CSV."""
    root = Path(data_dir)
    uni = load_universe_history(universe_path)
    universe_tickers = sorted(uni["ticker"].unique().tolist())

    existing_per_ticker: Dict[str, Dict[str, Any]] = {}
    prev_audit: Dict[str, Any] = {}
    if Path(audit_path).exists():
        try:
            prev_audit = json.loads(Path(audit_path).read_text(encoding="utf-8"))
            existing_per_ticker = dict(prev_audit.get("per_ticker") or {})
        except (OSError, ValueError):
            prev_audit = {}

    part_stats, partitions_meta, rows_by_source = _scan_partition_ticker_stats(root)
    q_df = _load_quarantine_csv(Path(quarantine_path))

    quar_by_ticker: Dict[str, int] = {}
    quar_by_reason: Dict[str, int] = {}
    quar_repaired = 0
    if not q_df.empty:
        if "ticker" in q_df.columns:
            quar_by_ticker = {str(k): int(v) for k, v in q_df["ticker"].astype(str).value_counts().items()}
        if "reason" in q_df.columns:
            quar_by_reason = {str(k): int(v) for k, v in q_df["reason"].astype(str).value_counts().items()}
        if "repaired_from_fallback" in q_df.columns:
            quar_repaired = int(q_df["repaired_from_fallback"].fillna(False).astype(bool).sum())

    merged_per_ticker: Dict[str, Dict[str, Any]] = {}
    all_tks = sorted(set(part_stats.keys()) | set(existing_per_ticker.keys()) | set((extra_per_ticker or {}).keys()))
    for tk in all_tks:
        rec: Dict[str, Any] = {}
        if tk in existing_per_ticker and isinstance(existing_per_ticker[tk], dict):
            rec.update(existing_per_ticker[tk])
        if extra_per_ticker and tk in extra_per_ticker:
            rec.update(extra_per_ticker[tk])
        if tk in part_stats:
            rec.update(part_stats[tk])
        rec["quarantined_rows"] = int(quar_by_ticker.get(tk, rec.get("quarantined_rows", 0)))
        merged_per_ticker[tk] = rec

    total_rows = sum(p["rows"] for p in partitions_meta)
    total_bytes = sum(p["bytes"] for p in partitions_meta)
    min_dates = [v["first_date"] for v in part_stats.values() if v.get("first_date")]
    max_dates = [v["last_date"] for v in part_stats.values() if v.get("last_date")]
    by_exchange: Dict[str, int] = {}
    for v in part_stats.values():
        ex = str(v.get("exchange", ""))
        if ex:
            by_exchange[ex] = by_exchange.get(ex, 0) + 1

    complete_count = sum(1 for tk in universe_tickers if merged_per_ticker.get(tk, {}).get("backfill_complete") is True)
    req_range_list = (
        [requested_range[0], requested_range[1]]
        if requested_range is not None
        else prev_audit.get("requested_range")
    )

    summary: Dict[str, Any] = {
        "generated_at_utc": _iso_utc(clock()),
        "data_mode": "ohlcv_live_full_market",
        "data_dir": root.resolve().relative_to(_REPO_ROOT).as_posix()
        if root.resolve().is_relative_to(_REPO_ROOT)
        else root.name,
        "universe_history_path": Path(universe_path).resolve().relative_to(_REPO_ROOT).as_posix()
        if Path(universe_path).resolve().is_relative_to(_REPO_ROOT)
        else Path(universe_path).name,
        "requested_range": req_range_list,
        "date_range": [min(min_dates), max(max_dates)] if min_dates and max_dates else [],
        "universe_tickers_total": len(universe_tickers),
        "tickers_with_history": len(part_stats),
        "tickers_complete": complete_count,
        "tickers_remaining": max(0, len(universe_tickers) - len(part_stats)),
        "tickers_by_exchange": by_exchange,
        "rows": int(total_rows),
        "rows_by_source": rows_by_source,
        "quarantine_rows_total": int(len(q_df)),
        "quarantine_by_reason": quar_by_reason,
        "quarantine_repaired_from_fallback": int(quar_repaired),
        "partitions_count": len(partitions_meta),
        "total_parquet_bytes": int(total_bytes),
        "total_parquet_mb": round(total_bytes / (1024.0 * 1024.0), 4),
        "partitions": partitions_meta,
        "units": {"prices": "thousand VND", "volume": "shares (order-matched)", "value_vnd": "VND (order-matched)"},
        "per_ticker": merged_per_ticker,
    }
    _atomic_write_text(Path(audit_path), json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return summary


# ---------------------------------------------------------------------------
# Seed from already-crawled expanded dataset (optional, read-only on source)
# ---------------------------------------------------------------------------
def seed_from_expanded_dataset(
    *,
    expanded_csv: Path | str = DEFAULT_EXPANDED_OHLCV_PATH,
    expanded_quarantine: Path | str = DEFAULT_EXPANDED_QUARANTINE_PATH,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    universe_path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    quarantine_path: Path | str = DEFAULT_QUARANTINE_PATH,
    start: date = date(2020, 1, 1),
    end: Optional[date] = None,
    clock: Callable[[], datetime] = _utc_now,
) -> Dict[str, Any]:
    """Seed overlapping equities from `data/vn_market_ohlcv.csv.gz` (read-only) with universe validity applied."""
    uni = load_universe_history(universe_path)
    uni_set = set(uni["ticker"].unique())
    cutoff_d = last_completed_session_date(clock=clock, universe_cfg=load_universe_config())
    eff_end_all = min(_to_date(end), cutoff_d) if end is not None else cutoff_d

    src_df = pd.read_csv(expanded_csv, parse_dates=["date"])
    src_df["ticker"] = src_df["ticker"].astype(str).str.upper()
    src_df = src_df.loc[
        src_df["ticker"].isin(uni_set)
        & (src_df["date"] >= pd.Timestamp(start))
        & (src_df["date"] <= pd.Timestamp(eff_end_all))
    ].copy()

    frames: List[pd.DataFrame] = []
    extra_meta: Dict[str, Dict[str, Any]] = {}
    fetched_at = _iso_utc(clock())

    for tk, grp in src_df.groupby("ticker", sort=True):
        tk_s = str(tk)
        intervals = ticker_valid_intervals(uni, tk_s)
        bounds = effective_fetch_bounds(intervals, start, eff_end_all)
        if bounds is None:
            continue
        eff_s, eff_e = bounds
        valid = apply_universe_validity(grp, intervals)
        if valid.empty:
            continue
        frames.append(valid)
        max_d = valid["date"].max().date()
        is_complete = max_d >= eff_e - timedelta(days=7)
        extra_meta[tk_s] = {
            "seeded_from": "data/vn_market_ohlcv.csv.gz",
            "backfill_complete": is_complete,
            "backfill_requested_range": [eff_s.isoformat(), eff_e.isoformat()],
        }

    if frames:
        all_df = pd.concat(frames, ignore_index=True)
        write_monthly_partitions(all_df, data_dir, fetched_at=fetched_at, merge=True)

    # Also copy matching equity quarantine rows (read-only on expanded quarantine)
    eq_q = _load_quarantine_csv(Path(expanded_quarantine))
    if not eq_q.empty and "ticker" in eq_q.columns:
        eq_q = eq_q.loc[eq_q["ticker"].astype(str).str.upper().isin(set(extra_meta.keys()))].copy()
        existing_q = _load_quarantine_csv(Path(quarantine_path))
        _save_quarantine_csv([existing_q, eq_q], Path(quarantine_path))

    return rebuild_audit(
        data_dir=data_dir,
        universe_path=universe_path,
        audit_path=audit_path,
        quarantine_path=quarantine_path,
        requested_range=(start.isoformat(), eff_end_all.isoformat()),
        extra_per_ticker=extra_meta,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# Backfill (local or sharded GHA matrix)
# ---------------------------------------------------------------------------
def _bronze_paths(bronze_dir: Path, ticker: str) -> Tuple[Path, Path]:
    return bronze_dir / f"{ticker}_cafef.csv", bronze_dir / f"{ticker}_vndirect.csv"


def _read_bronze_csv(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    try:
        return pd.read_csv(path, parse_dates=["date"])
    except (OSError, pd.errors.EmptyDataError, ValueError):
        return pd.DataFrame()


def run_backfill(
    *,
    start: date | datetime | str = date(2020, 1, 1),
    end: Optional[date | datetime | str] = None,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    universe_path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    quarantine_path: Path | str = DEFAULT_QUARANTINE_PATH,
    bronze_dir: Path | str = DEFAULT_BRONZE_DIR,
    shard_index: int = 0,
    shard_count: int = 1,
    shard_out: Optional[Path | str] = None,
    resume: bool = True,
    workers: int = 1,
    max_rps: float = 1.0,
    max_seconds: Optional[float] = None,
    max_tickers: Optional[int] = None,
    flush_every: int = 10,
    use_cache: bool = False,
    only: Optional[Sequence[str]] = None,
    clock: Callable[[], datetime] = _utc_now,
    fetch_fn: Optional[Callable[[Symbol, datetime, datetime], Tuple[pd.DataFrame, pd.DataFrame]]] = None,
) -> Dict[str, Any]:
    """Backfill full-market OHLCV into monthly parquets (resumable, sharded, <= 1 req/s per host)."""
    t0 = time.monotonic()
    universe_cfg = load_universe_config()
    risk_cfg = load_risk_config()
    bands = {str(k).upper(): float(v) for k, v in risk_cfg.get("price_bands", {}).items()}

    start_d = _to_date(start)
    cutoff_d = last_completed_session_date(clock=clock, universe_cfg=universe_cfg)
    end_d = min(_to_date(end), cutoff_d) if end is not None else cutoff_d

    uni = load_universe_history(universe_path)
    all_tickers = sorted(uni["ticker"].unique().tolist())
    if only:
        wanted = {str(t).strip().upper() for t in only}
        all_tickers = [t for t in all_tickers if t in wanted]

    shard_tickers = tickers_for_shard(all_tickers, shard_index=shard_index, shard_count=shard_count)

    skipped_complete: set[str] = set()
    if resume:
        already_done = completed_tickers_from_state(
            uni, start_d, end_d, data_dir=data_dir, audit_path=audit_path
        )
        skipped_complete = set(shard_tickers) & already_done
        todo_tickers = [t for t in shard_tickers if t not in already_done]
    else:
        todo_tickers = list(shard_tickers)

    if max_tickers is not None:
        todo_tickers = todo_tickers[: max(0, int(max_tickers))]

    target_parquet_dir = Path(shard_out) if shard_out is not None else Path(data_dir)
    target_parquet_dir.mkdir(parents=True, exist_ok=True)
    b_dir = Path(bronze_dir)
    b_dir.mkdir(parents=True, exist_ok=True)

    limiter = PerHostRateLimiter(max_rps=max_rps)
    local = threading.local()
    fetched_at = _iso_utc(clock())

    def _default_fetch(sym: Symbol, s_dt: datetime, e_dt: datetime) -> Tuple[pd.DataFrame, pd.DataFrame]:
        cp, vp = _bronze_paths(b_dir, sym.ticker)
        if use_cache and cp.exists() and vp.exists():
            return _read_bronze_csv(cp), _read_bronze_csv(vp)
        p, f = fetch_symbol_raw(sym, s_dt, e_dt, limiter, local)
        p.to_csv(cp, index=False)
        f.to_csv(vp, index=False)
        return p, f

    active_fetch = fetch_fn or _default_fetch

    pending_frames: List[pd.DataFrame] = []
    pending_quarantines: List[pd.DataFrame] = []
    batch_meta: Dict[str, Dict[str, Any]] = {}
    all_shard_meta: Dict[str, Dict[str, Any]] = {}
    all_shard_quarantines: List[pd.DataFrame] = []
    processed_count = 0
    stopped_by_time_budget = False

    def _flush_pending() -> None:
        if pending_frames:
            combined = pd.concat(pending_frames, ignore_index=True)
            write_monthly_partitions(combined, target_parquet_dir, fetched_at=fetched_at, merge=True)
            pending_frames.clear()
        if shard_out is None:
            if pending_quarantines:
                existing_q = _load_quarantine_csv(Path(quarantine_path))
                _save_quarantine_csv([existing_q, *pending_quarantines], Path(quarantine_path))
                pending_quarantines.clear()
            if batch_meta:
                rebuild_audit(
                    data_dir=data_dir,
                    universe_path=universe_path,
                    audit_path=audit_path,
                    quarantine_path=quarantine_path,
                    requested_range=(start_d.isoformat(), end_d.isoformat()),
                    extra_per_ticker=batch_meta,
                    clock=clock,
                )
                batch_meta.clear()

    def _process_one(tk: str) -> Tuple[str, pd.DataFrame, pd.DataFrame, Dict[str, Any]]:
        intervals = ticker_valid_intervals(uni, tk)
        bounds = effective_fetch_bounds(intervals, start_d, end_d)
        if bounds is None:
            return (
                tk,
                pd.DataFrame(columns=OUTPUT_COLUMNS),
                pd.DataFrame(),
                {
                    "valid_sessions": 0,
                    "backfill_complete": True,
                    "backfill_requested_range": [start_d.isoformat(), end_d.isoformat()],
                    "note": "no_active_interval_in_range",
                },
            )
        eff_s, eff_e = bounds
        s_dt = datetime(eff_s.year, eff_s.month, eff_s.day)
        e_dt = datetime(eff_e.year, eff_e.month, eff_e.day)
        latest_ex = intervals[-1][0]
        sym = Symbol(tk, latest_ex, "FULL", tk, tk, False)

        p, f = active_fetch(sym, s_dt, e_dt)
        clean, quar, stats = process_symbol(sym, p, f, s_dt, e_dt)
        if not clean.empty:
            clean["date"] = pd.to_datetime(clean["date"]).dt.normalize()
            clean = clean.loc[clean["date"] <= pd.Timestamp(eff_e)]
            clean = apply_universe_validity(clean, intervals)

        stats["valid_sessions"] = int(len(clean))
        stats["quarantined_rows"] = int(len(quar))
        stats["backfill_complete"] = True
        stats["backfill_requested_range"] = [eff_s.isoformat(), eff_e.isoformat()]
        if not clean.empty:
            stats["first_date"] = clean["date"].min().strftime("%Y-%m-%d")
            stats["last_date"] = clean["date"].max().strftime("%Y-%m-%d")
            stats["zero_volume_sessions"] = int((clean["volume"] <= 0).sum())
            stats["exchange"] = str(clean.iloc[-1]["exchange"])
            stats["band_breaches_by_year"] = band_audit(clean, bands.get(stats["exchange"].upper(), 0.07))
        return tk, clean, quar, stats

    # Sequential or small thread pool (each respects PerHostRateLimiter <= 1.0 req/s per host)
    eff_workers = max(1, int(workers))
    if eff_workers == 1:
        for idx, tk in enumerate(todo_tickers, 1):
            if max_seconds is not None and (time.monotonic() - t0) >= float(max_seconds):
                stopped_by_time_budget = True
                print(f"[TIME BUDGET] Reached {max_seconds:.0f}s after {processed_count} tickers; flushing.", flush=True)
                break
            try:
                tk_out, clean, quar, stats = _process_one(tk)
                if not clean.empty:
                    pending_frames.append(clean)
                if not quar.empty:
                    pending_quarantines.append(quar)
                    all_shard_quarantines.append(quar)
                batch_meta[tk_out] = stats
                all_shard_meta[tk_out] = stats
                processed_count += 1
                elapsed = time.monotonic() - t0
                print(
                    f"[{idx:3d}/{len(todo_tickers)}] {tk_out:6s} rows={len(clean):4d} "
                    f"quar={len(quar):2d} elapsed={elapsed:6.1f}s",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 — keep partial run honest, never fabricate
                err_rec = {
                    "backfill_complete": False,
                    "fetch_error": repr(exc),
                    "backfill_requested_range": [start_d.isoformat(), end_d.isoformat()],
                }
                batch_meta[tk] = err_rec
                all_shard_meta[tk] = err_rec
                print(f"[{idx:3d}/{len(todo_tickers)}] {tk:6s} FETCH ERROR: {exc!r}", flush=True)

            if flush_every > 0 and processed_count > 0 and processed_count % flush_every == 0:
                _flush_pending()
    else:
        idx_iter = iter(todo_tickers)
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            inflight: Dict[Any, str] = {}
            while True:
                while len(inflight) < eff_workers:
                    if max_seconds is not None and (time.monotonic() - t0) >= float(max_seconds):
                        stopped_by_time_budget = True
                        break
                    try:
                        nxt = next(idx_iter)
                    except StopIteration:
                        break
                    inflight[pool.submit(_process_one, nxt)] = nxt
                if not inflight:
                    break
                done_futs = next(as_completed(list(inflight.keys())))
                tk = inflight.pop(done_futs)
                try:
                    tk_out, clean, quar, stats = done_futs.result()
                    if not clean.empty:
                        pending_frames.append(clean)
                    if not quar.empty:
                        pending_quarantines.append(quar)
                        all_shard_quarantines.append(quar)
                    batch_meta[tk_out] = stats
                    all_shard_meta[tk_out] = stats
                    processed_count += 1
                    elapsed = time.monotonic() - t0
                    print(
                        f"[{processed_count:3d}/{len(todo_tickers)}] {tk_out:6s} rows={len(clean):4d} "
                        f"quar={len(quar):2d} elapsed={elapsed:6.1f}s",
                        flush=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    err_rec = {
                        "backfill_complete": False,
                        "fetch_error": repr(exc),
                        "backfill_requested_range": [start_d.isoformat(), end_d.isoformat()],
                    }
                    batch_meta[tk] = err_rec
                    all_shard_meta[tk] = err_rec
                    print(f"[ERR] {tk:6s} FETCH ERROR: {exc!r}", flush=True)

                if flush_every > 0 and processed_count > 0 and processed_count % flush_every == 0:
                    _flush_pending()

    _flush_pending()

    if shard_out is not None:
        s_dir = Path(shard_out)
        if all_shard_quarantines:
            _save_quarantine_csv(all_shard_quarantines, s_dir / "shard_quarantine.csv")
        shard_report = {
            "generated_at_utc": _iso_utc(clock()),
            "shard_index": shard_index,
            "shard_count": shard_count,
            "requested_range": [start_d.isoformat(), end_d.isoformat()],
            "shard_tickers_total": len(shard_tickers),
            "skipped_complete": len(skipped_complete),
            "processed_tickers": processed_count,
            "stopped_by_time_budget": stopped_by_time_budget,
            "seconds": round(time.monotonic() - t0, 1),
            "per_ticker": all_shard_meta,
        }
        _atomic_write_text(s_dir / "shard_audit.json", json.dumps(shard_report, indent=2, ensure_ascii=False, default=str))
        return shard_report

    summary = rebuild_audit(
        data_dir=data_dir,
        universe_path=universe_path,
        audit_path=audit_path,
        quarantine_path=quarantine_path,
        requested_range=(start_d.isoformat(), end_d.isoformat()),
        clock=clock,
    )
    summary["backfill_run"] = {
        "shard_index": shard_index,
        "shard_count": shard_count,
        "skipped_complete": len(skipped_complete),
        "processed_tickers": processed_count,
        "stopped_by_time_budget": stopped_by_time_budget,
        "seconds": round(time.monotonic() - t0, 1),
    }
    _atomic_write_text(Path(audit_path), json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return summary


# ---------------------------------------------------------------------------
# Merge shard outputs (final GHA job)
# ---------------------------------------------------------------------------
def merge_shard_outputs(
    shard_dirs: Sequence[Path | str],
    *,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    universe_path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    quarantine_path: Path | str = DEFAULT_QUARANTINE_PATH,
    clock: Callable[[], datetime] = _utc_now,
) -> Dict[str, Any]:
    """Merge shard monthly parquets, quarantine CSVs, and per-ticker audit metadata into `data_dir`."""
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    fetched_at = _iso_utc(clock())

    extra_meta: Dict[str, Dict[str, Any]] = {}
    quarantine_frames: List[pd.DataFrame] = [_load_quarantine_csv(Path(quarantine_path))]
    req_range: Optional[Tuple[str, str]] = None

    for s_raw in shard_dirs:
        s_dir = Path(s_raw)
        if not s_dir.exists():
            continue

        # Merge every monthly parquet file from this shard
        for _, _, p_path in iter_partition_paths(s_dir):
            part_df = pq.read_table(p_path).to_pandas()
            if not part_df.empty:
                write_monthly_partitions(part_df, root, fetched_at=fetched_at, merge=True)

        # Collect shard quarantine rows
        sq = _load_quarantine_csv(s_dir / "shard_quarantine.csv")
        if not sq.empty:
            quarantine_frames.append(sq)

        # Collect shard per-ticker metadata
        sa_path = s_dir / "shard_audit.json"
        if sa_path.exists():
            sa = json.loads(sa_path.read_text(encoding="utf-8"))
            if req_range is None and isinstance(sa.get("requested_range"), list) and len(sa["requested_range"]) == 2:
                req_range = (str(sa["requested_range"][0]), str(sa["requested_range"][1]))
            for tk, info in (sa.get("per_ticker") or {}).items():
                if isinstance(info, dict):
                    extra_meta[str(tk)] = info

    _save_quarantine_csv(quarantine_frames, Path(quarantine_path))
    return rebuild_audit(
        data_dir=root,
        universe_path=universe_path,
        audit_path=audit_path,
        quarantine_path=quarantine_path,
        requested_range=req_range,
        extra_per_ticker=extra_meta,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# Daily incremental refresh (rewrites only changed monthly partitions)
# ---------------------------------------------------------------------------
def update_full_market_daily(
    *,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    universe_path: Path | str = DEFAULT_UNIVERSE_HISTORY_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    quarantine_path: Path | str = DEFAULT_QUARANTINE_PATH,
    end: Optional[date | datetime | str] = None,
    lookback_days: int = 45,
    workers: int = 1,
    max_rps: float = 1.0,
    only: Optional[Sequence[str]] = None,
    clock: Callable[[], datetime] = _utc_now,
    fetch_fn: Optional[Callable[[Symbol, datetime, datetime], Tuple[pd.DataFrame, pd.DataFrame]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Incrementally refresh full-market OHLCV; returns dict mapping ticker -> status report."""
    t0 = time.monotonic()
    universe_cfg = load_universe_config()
    cutoff_d = last_completed_session_date(clock=clock, universe_cfg=universe_cfg)
    effective_end_d = min(_to_date(end), cutoff_d) if end is not None else cutoff_d
    cutoff_ts = pd.Timestamp(effective_end_d)

    uni = load_universe_history(universe_path)
    tickers = sorted(uni["ticker"].unique().tolist())
    if only:
        wanted = {str(t).strip().upper() for t in only}
        tickers = [t for t in tickers if t in wanted]

    # Load stored recent window (and full history only for tickers that actually rescale)
    part_stats, _, _ = _scan_partition_ticker_stats(Path(data_dir))
    global_max_dates = [_parse_optional_date(v["last_date"]) for v in part_stats.values() if v.get("last_date")]
    stored_last_d = max((d for d in global_max_dates if d is not None), default=effective_end_d - timedelta(days=lookback_days))
    window_start_d = min(stored_last_d - timedelta(days=lookback_days), effective_end_d)

    # Read stored rows covering the overlap window once (pruned to recent 2-3 monthly partitions)
    stored_window = load_full_market(window_start_d, effective_end_d, data_dir=data_dir, tickers=tickers)
    stored_window_by_tk: Dict[str, pd.DataFrame] = (
        {str(tk): g.reset_index(drop=True) for tk, g in stored_window.groupby("ticker", sort=False)}
        if not stored_window.empty
        else {}
    )

    limiter = PerHostRateLimiter(max_rps=max_rps)
    local = threading.local()
    active_fetch = fetch_fn or (lambda sym, s_dt, e_dt: fetch_symbol_raw(sym, s_dt, e_dt, limiter, local))

    per_ticker_status: Dict[str, Dict[str, Any]] = {}
    new_quarantines: List[pd.DataFrame] = []
    changed_recent_frames: List[pd.DataFrame] = []
    rescaled_tickers: Dict[str, Tuple[float, date]] = {}
    fetched_at = _iso_utc(clock())

    def _refresh_one(tk: str) -> Tuple[str, Optional[pd.DataFrame], pd.DataFrame, Dict[str, Any], Optional[Tuple[float, date]]]:
        intervals = ticker_valid_intervals(uni, tk)
        if not intervals:
            return tk, None, pd.DataFrame(), {"status": "inactive_no_intervals"}, None

        # Check Review Focus 4: if all intervals closed (e.g. moved to UPCoM), clamp end to max(valid_to)
        all_closed = all(vt is not None for _, _, vt in intervals)
        max_vt = max(vt for _, _, vt in intervals if vt is not None) if all_closed else None
        pinfo = part_stats.get(tk)
        tk_stored_last = _parse_optional_date(pinfo["last_date"]) if pinfo else None

        if max_vt is not None:
            if tk_stored_last is not None and tk_stored_last >= max_vt:
                return (
                    tk,
                    None,
                    pd.DataFrame(),
                    {
                        "status": "inactive_after_valid_to",
                        "stored_last": tk_stored_last.isoformat(),
                        "valid_to": max_vt.isoformat(),
                    },
                    None,
                )
            if max_vt < window_start_d and tk_stored_last is not None:
                return (
                    tk,
                    None,
                    pd.DataFrame(),
                    {
                        "status": "inactive_after_valid_to",
                        "stored_last": tk_stored_last.isoformat(),
                        "valid_to": max_vt.isoformat(),
                    },
                    None,
                )

        tk_end_d = min(effective_end_d, max_vt) if max_vt is not None else effective_end_d
        bounds = effective_fetch_bounds(intervals, window_start_d, tk_end_d)
        if bounds is None:
            return (
                tk,
                None,
                pd.DataFrame(),
                {
                    "status": "inactive_after_valid_to",
                    "stored_last": tk_stored_last.isoformat() if tk_stored_last else None,
                    "valid_to": max_vt.isoformat() if max_vt else None,
                },
                None,
            )

        tk_start_d, tk_end_d = bounds
        s_dt = datetime(tk_start_d.year, tk_start_d.month, tk_start_d.day)
        e_dt = datetime(tk_end_d.year, tk_end_d.month, tk_end_d.day)
        latest_ex = intervals[-1][0]
        sym = Symbol(tk, latest_ex, "FULL", tk, tk, False)

        p, f = active_fetch(sym, s_dt, e_dt)
        clean, quar, _ = process_symbol(sym, p, f, s_dt, e_dt)
        if not clean.empty:
            clean["date"] = pd.to_datetime(clean["date"]).dt.normalize()
            # Defense in depth: strictly reject intraday bars after cutoff_ts and post-valid_to rows
            clean = clean.loc[clean["date"] <= cutoff_ts]
            clean = apply_universe_validity(clean, intervals)

        old_win = stored_window_by_tk.get(tk)
        if old_win is None or old_win.empty:
            if tk_stored_last is None:
                # Brand-new ticker (e.g. fresh IPO) with no stored history yet
                if clean.empty:
                    return tk, None, quar, {"status": "rejected_no_fresh_data", "stored_last": None}, None
                rep = {
                    "status": "initialized",
                    "stored_last": None,
                    "sessions_added": int(len(clean)),
                    "new_last": clean["date"].max().strftime("%Y-%m-%d"),
                }
                return tk, clean, quar, rep, None
            # Ticker had older stored rows before window_start_d (e.g. resumed after halt): load its tail
            old_win = load_full_market(
                max(date(2020, 1, 1), tk_stored_last - timedelta(days=lookback_days)),
                effective_end_d,
                data_dir=data_dir,
                tickers=[tk],
            )

        merged_win, rep = merge_ticker(old_win.reset_index(drop=True), clean)
        status = rep["status"]
        if status in ("appended", "corrected_last_session"):
            # Write ONLY rows strictly after stored_last (or the corrected last session itself) so earlier
            # monthly partitions are never rewritten!
            if status == "appended":
                delta = merged_win.loc[merged_win["date"] > pd.Timestamp(tk_stored_last)]
            else:
                delta = merged_win.loc[merged_win["date"] >= pd.Timestamp(tk_stored_last)]
            return tk, delta.reset_index(drop=True), quar, rep, None
        if status == "rescaled_and_appended":
            cutoff_rescale = old_win["date"].min().date() - timedelta(days=1)
            return tk, merged_win, quar, rep, (float(rep["basis_factor"]), cutoff_rescale)
        return tk, None, quar, rep, None

    eff_workers = max(1, int(workers))
    if eff_workers == 1:
        results = []
        for tk in tickers:
            try:
                results.append(_refresh_one(tk))
            except Exception as exc:  # noqa: BLE001
                results.append((tk, None, pd.DataFrame(), {"status": "rejected_fetch_error", "error": repr(exc)}, None))
    else:
        results = []
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            futs = {pool.submit(_refresh_one, tk): tk for tk in tickers}
            for fut in as_completed(futs):
                tk = futs[fut]
                try:
                    results.append(fut.result())
                except Exception as exc:  # noqa: BLE001
                    results.append((tk, None, pd.DataFrame(), {"status": "rejected_fetch_error", "error": repr(exc)}, None))

    for tk, delta_df, quar, rep, rescale_factor in sorted(results, key=lambda x: x[0]):
        per_ticker_status[tk] = rep
        if not quar.empty:
            new_quarantines.append(quar)
        if rescale_factor is not None and delta_df is not None:
            rescaled_tickers[tk] = rescale_factor
            changed_recent_frames.append(delta_df)
        elif delta_df is not None and not delta_df.empty:
            changed_recent_frames.append(delta_df)

    # Apply rescaling to earlier historical months ONLY for tickers whose basis changed
    if rescaled_tickers:
        hist_frames: List[pd.DataFrame] = []
        for tk, (factor, cutoff_rescale) in rescaled_tickers.items():
            full_tk = load_full_market(date(2000, 1, 1), cutoff_rescale, data_dir=data_dir, tickers=[tk])
            if not full_tk.empty:
                full_tk["adj_close"] = (full_tk["adj_close"] * factor).round(4)
                hist_frames.append(full_tk)
        if hist_frames:
            write_monthly_partitions(
                pd.concat(hist_frames, ignore_index=True),
                data_dir,
                fetched_at=fetched_at,
                merge=True,
                replace_tickers=set(rescaled_tickers.keys()),
            )

    any_changed = bool(changed_recent_frames or rescaled_tickers)
    if changed_recent_frames:
        write_monthly_partitions(
            pd.concat(changed_recent_frames, ignore_index=True),
            data_dir,
            fetched_at=fetched_at,
            merge=True,
        )

    if any_changed:
        if new_quarantines:
            existing_q = _load_quarantine_csv(Path(quarantine_path))
            _save_quarantine_csv([existing_q, *new_quarantines], Path(quarantine_path))
        summary = rebuild_audit(
            data_dir=data_dir,
            universe_path=universe_path,
            audit_path=audit_path,
            quarantine_path=quarantine_path,
            clock=clock,
        )
        statuses: Dict[str, int] = {}
        for rep in per_ticker_status.values():
            st = str(rep.get("status", "unknown"))
            statuses[st] = statuses.get(st, 0) + 1
        summary["last_daily_update"] = {
            "ran_at_utc": fetched_at,
            "eod_cutoff_date": effective_end_d.isoformat(),
            "window_start": window_start_d.isoformat(),
            "status_counts": statuses,
            "seconds": round(time.monotonic() - t0, 1),
        }
        _atomic_write_text(Path(audit_path), json.dumps(summary, indent=2, ensure_ascii=False, default=str))

    return per_ticker_status


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Full-market HOSE + HNX universe history & OHLCV pipeline.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--build-universe", action="store_true", help="Build/update data/full_market/universe_history.csv.")
    mode.add_argument("--seed-from-expanded", action="store_true", help="Seed overlapping equities from vn_market_ohlcv.csv.gz.")
    mode.add_argument("--backfill", action="store_true", help="Backfill full-market OHLCV into monthly parquets.")
    mode.add_argument("--merge-shards", nargs="+", metavar="SHARD_DIR", help="Merge shard output dirs into data/full_market.")
    mode.add_argument("--daily", action="store_true", help="Run daily incremental OHLCV refresh.")

    parser.add_argument("--from-phase0", action="store_true", help="With --build-universe: seed from docs/phase0/full_market_universe.csv.")
    parser.add_argument("--start", default="2020-01-01", help="Start date YYYY-MM-DD (default: 2020-01-01).")
    parser.add_argument("--end", default=None, help="End date YYYY-MM-DD (clamped to last completed ICT session).")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--universe-path", default=str(DEFAULT_UNIVERSE_HISTORY_PATH))
    parser.add_argument("--audit-path", default=str(DEFAULT_AUDIT_PATH))
    parser.add_argument("--quarantine-path", default=str(DEFAULT_QUARANTINE_PATH))
    parser.add_argument("--bronze-dir", default=str(DEFAULT_BRONZE_DIR))
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--shard-out", default=None, help="Write shard outputs to this dir instead of data_dir.")
    parser.add_argument("--no-resume", action="store_true", help="Re-fetch tickers even if already complete.")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--max-rps", type=float, default=1.0, help="Per-host rate cap (hard-capped at 1.0 req/s).")
    parser.add_argument("--max-seconds", type=float, default=None, help="Graceful time budget in seconds.")
    parser.add_argument("--max-tickers", type=int, default=None, help="Optional cap on tickers processed.")
    parser.add_argument("--flush-every", type=int, default=10, help="Flush partitions/audit every N tickers.")
    parser.add_argument("--use-cache", action="store_true", help="Reuse data/bronze_full_market raw CSVs.")
    parser.add_argument("--lookback-days", type=int, default=45, help="Trailing lookback days for --daily.")
    parser.add_argument("--only", nargs="*", default=None, help="Restrict to specific tickers.")
    args = parser.parse_args(argv)

    if args.build_universe:
        if args.from_phase0:
            uni = seed_universe_history_from_phase0(output_path=args.universe_path)
        else:
            existing = load_universe_history(args.universe_path) if Path(args.universe_path).exists() else pd.DataFrame(columns=UNIVERSE_HISTORY_COLUMNS)
            current = fetch_current_listed_universe()
            as_of = last_completed_session_date(universe_cfg=load_universe_config())
            uni = reconcile_universe_history(existing, current, as_of=as_of)
            save_universe_history(uni, args.universe_path)
        print(json.dumps({"universe_rows": len(uni), "exchanges": uni["exchange"].value_counts().to_dict()}, indent=2))
        return 0

    if args.seed_from_expanded:
        summary = seed_from_expanded_dataset(
            data_dir=args.data_dir,
            universe_path=args.universe_path,
            audit_path=args.audit_path,
            quarantine_path=args.quarantine_path,
            start=_to_date(args.start),
            end=_to_date(args.end) if args.end else None,
        )
        brief = {k: v for k, v in summary.items() if k not in ("per_ticker", "partitions")}
        print(json.dumps(brief, indent=2, ensure_ascii=False, default=str))
        return 0

    if args.backfill:
        summary = run_backfill(
            start=_to_date(args.start),
            end=_to_date(args.end) if args.end else None,
            data_dir=args.data_dir,
            universe_path=args.universe_path,
            audit_path=args.audit_path,
            quarantine_path=args.quarantine_path,
            bronze_dir=args.bronze_dir,
            shard_index=args.shard_index,
            shard_count=args.shard_count,
            shard_out=args.shard_out,
            resume=not args.no_resume,
            workers=args.workers,
            max_rps=args.max_rps,
            max_seconds=args.max_seconds,
            max_tickers=args.max_tickers,
            flush_every=args.flush_every,
            use_cache=args.use_cache,
            only=args.only,
        )
        brief = {k: v for k, v in summary.items() if k not in ("per_ticker", "partitions")}
        print(json.dumps(brief, indent=2, ensure_ascii=False, default=str))
        return 0

    if args.merge_shards:
        summary = merge_shard_outputs(
            shard_dirs=args.merge_shards,
            data_dir=args.data_dir,
            universe_path=args.universe_path,
            audit_path=args.audit_path,
            quarantine_path=args.quarantine_path,
        )
        brief = {k: v for k, v in summary.items() if k not in ("per_ticker", "partitions")}
        print(json.dumps(brief, indent=2, ensure_ascii=False, default=str))
        return 0

    if args.daily:
        status_map = update_full_market_daily(
            data_dir=args.data_dir,
            universe_path=args.universe_path,
            audit_path=args.audit_path,
            quarantine_path=args.quarantine_path,
            end=_to_date(args.end) if args.end else None,
            lookback_days=args.lookback_days,
            workers=args.workers,
            max_rps=args.max_rps,
            only=args.only,
        )
        counts: Dict[str, int] = {}
        for rep in status_map.values():
            st = str(rep.get("status", "unknown"))
            counts[st] = counts.get(st, 0) + 1
        print(json.dumps({"tickers_checked": len(status_map), "status_counts": counts}, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

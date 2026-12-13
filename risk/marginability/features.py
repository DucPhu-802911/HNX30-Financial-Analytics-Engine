"""Point-in-time feature builder for the Phase 2 marginability forecasting model.

Strict invariants:
  - Every feature at `(as_of, exchange, ticker)` uses strictly data dated `<= as_of`.
  - Market/liquidity/drawdown/beta factors are computed by reusing
    `risk.metrics.compute_ohlcv_live_metrics` and `risk.scoring.compute_risk_scores` (no copy).
  - Disclosures use `ingestion.disclosures.events_known_at` (`event_date <= as_of`).
  - Financials use `ingestion.disclosures.financials_known_at` (`public_date <= as_of`; Review Focus 2).
  - Margin lists use `ingestion.margin_lists.store.ineligible_at` and full lists with
    `announce_date <= as_of` (Review Focus 1).
  - Missing price history is NEVER filled: `(as_of, exchange, ticker)` rows without OHLCV
    observations `<= as_of` are dropped and counted in `data/marginability_audit.json`.

CLI (rerunnable after price backfill updates):
  python -m risk.marginability.features
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import re
import sys
from typing import Any

import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ingestion.disclosures import (  # noqa: E402
    DEFAULT_EVENTS_PATH,
    DEFAULT_FINANCIALS_PATH,
    VALID_EVENT_TYPES,
    events_known_at,
    financials_known_at,
)
from ingestion.full_market import (  # noqa: E402
    DEFAULT_DATA_DIR,
    DEFAULT_EXPANDED_OHLCV_PATH,
    DEFAULT_UNIVERSE_HISTORY_PATH,
    load_full_market,
    load_universe_history,
)
from ingestion.margin_lists.store import (  # noqa: E402
    DEFAULT_LISTS_PATH,
    ineligible_at,
    load_lists,
)
from risk.config import load_risk_config, load_universe_config  # noqa: E402
from risk.marginability import load_marginability_config  # noqa: E402
from risk.marginability.labels import (  # noqa: E402
    DEFAULT_AUDIT_PATH,
    DEFAULT_DELISTED_PATH,
    DEFAULT_LABELS_PATH,
    _is_common_stock,
    _quarter_label,
    load_labels,
    write_audit_section,
)
from risk.metrics import INDEX_TICKERS, compute_ohlcv_live_metrics  # noqa: E402
from risk.scoring import compute_risk_scores  # noqa: E402

DEFAULT_FEATURES_PATH = _REPO_ROOT / "data" / "marginability_features.parquet"

_QUARTER_PERIOD_RE = re.compile(r"^(\d{4})Q([1-4])$")
_ANNUAL_PERIOD_RE = re.compile(r"^(\d{4})$")


def _to_date(value: date | datetime | pd.Timestamp | str) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _parse_optional_date(value: Any) -> date | None:
    if value is None or pd.isna(value):
        return None
    s = str(value).strip()
    if not s or s.lower() == "nan":
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        ts = pd.to_datetime(s, errors="coerce")
        return None if pd.isna(ts) else ts.date()


def _normalize_ohlcv(df: pd.DataFrame | None) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(
            columns=["date", "ticker", "exchange", "open", "high", "low", "close", "adj_close", "volume", "value_vnd"]
        )
    out = df.copy()
    out["date"] = pd.to_datetime(out["date"]).dt.normalize()
    out["ticker"] = out["ticker"].astype(str).str.strip().str.upper()
    if "exchange" in out.columns:
        out["exchange"] = out["exchange"].fillna("").astype(str).str.strip().str.upper()
    else:
        out["exchange"] = ""
    for col in ("open", "high", "low", "close", "adj_close", "volume", "value_vnd"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
        else:
            out[col] = np.nan
    keep = ["date", "ticker", "exchange", "open", "high", "low", "close", "adj_close", "volume", "value_vnd"]
    return out[keep]


def _combine_ohlcv(
    ohlcv: pd.DataFrame | None,
    delisted_ohlcv: pd.DataFrame | None,
    benchmark_ohlcv: pd.DataFrame | None,
) -> pd.DataFrame:
    frames = [
        _normalize_ohlcv(f)
        for f in (ohlcv, delisted_ohlcv, benchmark_ohlcv)
        if f is not None and not f.empty
    ]
    if not frames:
        return _normalize_ohlcv(None)
    combined = pd.concat(frames, ignore_index=True)
    combined = (
        combined.drop_duplicates(subset=["ticker", "date"], keep="first")
        .sort_values(["ticker", "date"], kind="mergesort")
        .reset_index(drop=True)
    )
    return combined


def _load_benchmark_ohlcv(
    start: date,
    end: date,
    path: Path | str = DEFAULT_EXPANDED_OHLCV_PATH,
) -> pd.DataFrame:
    p = Path(path)
    if not p.exists():
        return _normalize_ohlcv(None)
    df = pd.read_csv(p, parse_dates=["date"])
    df["ticker"] = df["ticker"].astype(str).str.strip().str.upper()
    mask = (
        df["ticker"].isin(INDEX_TICKERS)
        & (df["date"] >= pd.Timestamp(start))
        & (df["date"] <= pd.Timestamp(end))
    )
    return _normalize_ohlcv(df.loc[mask])


def _load_delisted_ohlcv(
    start: date,
    end: date,
    path: Path | str = DEFAULT_DELISTED_PATH,
) -> pd.DataFrame:
    p = Path(path)
    if not p.exists():
        return _normalize_ohlcv(None)
    df = pd.read_csv(p, parse_dates=["date"])
    mask = (df["date"] >= pd.Timestamp(start)) & (df["date"] <= pd.Timestamp(end))
    return _normalize_ohlcv(df.loc[mask])


def _compute_financial_features_at(
    fin_known: pd.DataFrame,
    tickers: Sequence[str],
    quarter_windows: Sequence[int],
) -> pd.DataFrame:
    """Compute strictly point-in-time financial features from statements already filtered `public_date <= as_of`."""
    cols = (
        ["ticker"]
        + [f"fin_net_income_{q}q_bn" for q in quarter_windows]
        + [
            "fin_consecutive_loss_quarters",
            "fin_revenue_yoy",
            "fin_latest_annual_net_income_bn",
            "fin_quarters_available",
        ]
    )
    ticker_set = set(tickers)
    if fin_known is None or fin_known.empty:
        rows = []
        for tk in tickers:
            rec: dict[str, Any] = {"ticker": tk}
            for q in quarter_windows:
                rec[f"fin_net_income_{q}q_bn"] = np.nan
            rec["fin_consecutive_loss_quarters"] = np.nan
            rec["fin_revenue_yoy"] = np.nan
            rec["fin_latest_annual_net_income_bn"] = np.nan
            rec["fin_quarters_available"] = 0
            rows.append(rec)
        return pd.DataFrame(rows, columns=cols)

    sub = fin_known.copy()
    sub["_ticker"] = sub["ticker"].astype(str).str.strip().str.upper()
    sub = sub.loc[sub["_ticker"].isin(ticker_set)].copy()
    sub["_period"] = sub["period"].astype(str).str.strip().str.upper()
    sub["_rev"] = pd.to_numeric(sub["revenue"], errors="coerce")
    ni = pd.to_numeric(sub["net_income"], errors="coerce")
    ni_p = pd.to_numeric(sub["net_income_parent"], errors="coerce")
    sub["_npat"] = ni_p.where(ni_p.notna(), ni)

    grouped = {str(tk): grp for tk, grp in sub.groupby("_ticker", sort=False)}
    rows = []
    for tk in tickers:
        grp = grouped.get(tk)
        rec = {"ticker": tk}
        for q in quarter_windows:
            rec[f"fin_net_income_{q}q_bn"] = np.nan
        rec["fin_consecutive_loss_quarters"] = np.nan
        rec["fin_revenue_yoy"] = np.nan
        rec["fin_latest_annual_net_income_bn"] = np.nan
        rec["fin_quarters_available"] = 0

        if grp is None or grp.empty:
            rows.append(rec)
            continue

        q_records: list[tuple[int, int, float, float]] = []
        a_records: list[tuple[int, float]] = []
        for _, r in grp.iterrows():
            per = str(r["_period"])
            mq = _QUARTER_PERIOD_RE.match(per)
            if mq:
                q_records.append((int(mq.group(1)), int(mq.group(2)), float(r["_rev"]), float(r["_npat"])))
                continue
            ma = _ANNUAL_PERIOD_RE.match(per)
            if ma:
                a_records.append((int(ma.group(1)), float(r["_npat"])))

        if q_records:
            q_records.sort(key=lambda item: (item[0], item[1]))
            n_q = len(q_records)
            rec["fin_quarters_available"] = n_q

            npat_bn = [item[3] / 1e9 if np.isfinite(item[3]) else np.nan for item in q_records]
            for q in quarter_windows:
                if n_q >= q:
                    seg = npat_bn[-q:]
                    if all(np.isfinite(v) for v in seg):
                        rec[f"fin_net_income_{q}q_bn"] = float(sum(seg))

            consec = 0
            for val in reversed(npat_bn):
                if np.isfinite(val) and val < 0.0:
                    consec += 1
                else:
                    break
            rec["fin_consecutive_loss_quarters"] = float(consec)

            # Revenue YoY for the latest published quarter vs same quarter 1 year earlier
            latest_yr, latest_q, latest_rev, _ = q_records[-1]
            if np.isfinite(latest_rev):
                rev_by_yq = {(y, q): rev for y, q, rev, _ in q_records}
                prev_rev = rev_by_yq.get((latest_yr - 1, latest_q))
                if prev_rev is not None and np.isfinite(prev_rev) and abs(prev_rev) > 0.0:
                    rec["fin_revenue_yoy"] = float((latest_rev - prev_rev) / abs(prev_rev))

        if a_records:
            a_records.sort(key=lambda item: item[0])
            latest_ann_ni = a_records[-1][1]
            if np.isfinite(latest_ann_ni):
                rec["fin_latest_annual_net_income_bn"] = float(latest_ann_ni / 1e9)

        rows.append(rec)

    return pd.DataFrame(rows, columns=cols)


def _compute_disclosure_features_at(
    events: pd.DataFrame | None,
    as_of: date,
    tickers: Sequence[str],
    *,
    windows: Sequence[int],
    event_types: Sequence[str],
    status_lookback_days: int,
    status_event_types: Sequence[str],
) -> pd.DataFrame:
    """Compute strictly point-in-time disclosure window counts and latest status flags at `as_of`."""
    ticker_list = list(tickers)
    ticker_set = set(ticker_list)
    out = pd.DataFrame({"ticker": ticker_list})

    for w in windows:
        w_int = int(w)
        ev_w = events_known_at(events, as_of=as_of, lookback_days=w_int) if events is not None else pd.DataFrame()
        counts_by_et: dict[str, dict[str, int]] = {et: {} for et in event_types}
        total_by_tk: dict[str, int] = {}
        if not ev_w.empty:
            tks = ev_w["ticker"].astype(str).str.strip().str.upper()
            ets = ev_w["event_type"].astype(str).str.strip().str.lower()
            mask = tks.isin(ticker_set)
            if mask.any():
                sub = pd.DataFrame({"ticker": tks.loc[mask], "event_type": ets.loc[mask]})
                for (tk, et), cnt in sub.groupby(["ticker", "event_type"]).size().items():
                    if et in counts_by_et:
                        counts_by_et[str(et)][str(tk)] = int(cnt)
                    total_by_tk[str(tk)] = total_by_tk.get(str(tk), 0) + int(cnt)
        for et in event_types:
            out[f"ev_{et}_{w_int}d"] = [int(counts_by_et[et].get(tk, 0)) for tk in ticker_list]
        out[f"ev_total_{w_int}d"] = [int(total_by_tk.get(tk, 0)) for tk in ticker_list]

    # Latest status flag as of t (within status_lookback_days; tie-break by configured severity order)
    sev_rank = {str(et).lower(): idx for idx, et in enumerate(status_event_types)}
    ev_st = (
        events_known_at(events, as_of=as_of, lookback_days=int(status_lookback_days))
        if events is not None
        else pd.DataFrame()
    )
    latest_status_by_tk: dict[str, str] = {}
    if not ev_st.empty:
        ev_st = ev_st.copy()
        ev_st["_tk"] = ev_st["ticker"].astype(str).str.strip().str.upper()
        ev_st["_et"] = ev_st["event_type"].astype(str).str.strip().str.lower()
        ev_st = ev_st.loc[ev_st["_tk"].isin(ticker_set) & ev_st["_et"].isin(sev_rank.keys())].copy()
        if not ev_st.empty:
            ev_st["_dt"] = pd.to_datetime(ev_st["event_date"], errors="coerce")
            ev_st["_sev"] = ev_st["_et"].map(sev_rank)
            ev_st = ev_st.sort_values(["_tk", "_dt", "_sev"], kind="mergesort")
            latest = ev_st.groupby("_tk", sort=False).tail(1)
            latest_status_by_tk = dict(zip(latest["_tk"], latest["_et"]))

    for st in status_event_types:
        st_l = str(st).lower()
        out[f"status_{st_l}"] = [1 if latest_status_by_tk.get(tk) == st_l else 0 for tk in ticker_list]
    out["status_any_distress"] = [1 if tk in latest_status_by_tk else 0 for tk in ticker_list]
    return out


def _times_on_list_counts(
    lists: pd.DataFrame | None,
    as_of: date,
    exchange: str,
    last_n_quarters: int,
) -> dict[str, int]:
    """Count appearances per ticker in the last `last_n_quarters` official full lists with `announce_date <= as_of`."""
    if lists is None or lists.empty or last_n_quarters <= 0:
        return {}
    ex_u = str(exchange).strip().upper()
    df = lists.copy()
    ex_col = df["exchange"].astype(str).str.strip().str.upper()
    lt_col = df["list_type"].astype(str).str.strip().str.lower()
    sub = df.loc[(ex_col == ex_u) & (lt_col == "full_list")].copy()
    if sub.empty:
        return {}
    parsed = pd.to_datetime(sub["announce_date"], errors="coerce")
    sub = sub.loc[parsed.notna()].copy()
    sub["_dt"] = parsed.loc[sub.index].dt.date
    sub = sub.loc[sub["_dt"] <= as_of].copy()
    if sub.empty:
        return {}
    recent_dates = sorted(sub["_dt"].unique())[-int(last_n_quarters) :]
    sub = sub.loc[sub["_dt"].isin(recent_dates)].copy()
    sub["_tk"] = sub["ticker"].astype(str).str.strip().str.upper()
    # Deduplicate (announce_date, ticker) so each list counts at most once
    sub = sub.drop_duplicates(subset=["_dt", "_tk"])
    return {str(k): int(v) for k, v in sub["_tk"].value_counts().items()}


def _build_valid_from_lookup(
    universe_history: pd.DataFrame | None,
) -> tuple[dict[tuple[str, str], list[date]], dict[str, list[date]]]:
    by_ex_tk: dict[tuple[str, str], list[date]] = {}
    by_tk: dict[str, list[date]] = {}
    if universe_history is None or universe_history.empty:
        return by_ex_tk, by_tk
    for _, row in universe_history.iterrows():
        tk = str(row.get("ticker", "")).strip().upper()
        ex = str(row.get("exchange", "")).strip().upper()
        vf = _parse_optional_date(row.get("valid_from"))
        if not tk or vf is None:
            continue
        by_ex_tk.setdefault((ex, tk), []).append(vf)
        by_tk.setdefault(tk, []).append(vf)
    for vals in by_ex_tk.values():
        vals.sort()
    for vals in by_tk.values():
        vals.sort()
    return by_ex_tk, by_tk


def _days_since_listing_at(
    as_of: date,
    exchange: str,
    ticker: str,
    by_ex_tk: Mapping[tuple[str, str], list[date]],
    by_tk: Mapping[str, list[date]],
) -> float:
    cands = [d for d in by_ex_tk.get((exchange, ticker), ()) if d <= as_of]
    if not cands:
        cands = [d for d in by_tk.get(ticker, ()) if d <= as_of]
    if not cands:
        return float("nan")
    return float((as_of - cands[-1]).days)


def build_features(
    labels: pd.DataFrame,
    *,
    ohlcv: pd.DataFrame | None = None,
    delisted_ohlcv: pd.DataFrame | None = None,
    benchmark_ohlcv: pd.DataFrame | None = None,
    events: pd.DataFrame | None = None,
    financials: pd.DataFrame | None = None,
    lists: pd.DataFrame | None = None,
    universe_history: pd.DataFrame | None = None,
    cfg: Mapping[str, Any] | None = None,
    risk_cfg: Mapping[str, Any] | None = None,
    universe_cfg: Mapping[str, Any] | None = None,
    audit: dict[str, Any] | None = None,
) -> pd.DataFrame:
    """Build strictly point-in-time features keyed by `(as_of, exchange, ticker)`.

    Rows without price history `<= as_of` are dropped (never filled) and counted in `audit`.
    """
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    feat_cfg = model_cfg.get("features") or {}
    label_cfg = model_cfg.get("labels") or {}

    price_lookback_days = int(feat_cfg.get("price_lookback_days", 420))
    min_price_sessions = int(feat_cfg.get("min_price_sessions", 1))
    disc_windows = [int(w) for w in (feat_cfg.get("disclosure_windows_days") or (90, 180, 365))]
    status_lookback_days = int(feat_cfg.get("status_lookback_days", 365))
    status_event_types = [str(s).lower() for s in (feat_cfg.get("status_event_types") or ("warning", "control", "restriction", "suspension"))]
    event_types = [str(e).lower() for e in (feat_cfg.get("event_types") or VALID_EVENT_TYPES)]
    fin_windows = [int(q) for q in (feat_cfg.get("financial_quarter_windows") or (1, 2, 4))]
    list_history_quarters = int(feat_cfg.get("list_history_quarters", 8))
    nz_vol_window = int(feat_cfg.get("nonzero_volume_window", 20))
    configured_exchanges = [str(e).strip().upper() for e in (label_cfg.get("exchanges") or ("HOSE", "HNX"))]

    r_cfg = dict(risk_cfg) if risk_cfg is not None else load_risk_config()
    u_cfg = dict(universe_cfg) if universe_cfg is not None else load_universe_config()

    if labels is None or labels.empty:
        empty = pd.DataFrame(columns=["as_of", "exchange", "ticker"])
        if audit is not None:
            audit.update({"rows_in": 0, "rows_out": 0, "dropped_missing_price": 0})
        return empty

    lbl = labels.copy()
    lbl["as_of"] = lbl["as_of"].map(_to_date)
    lbl["exchange"] = lbl["exchange"].astype(str).str.strip().str.upper()
    lbl["ticker"] = lbl["ticker"].astype(str).str.strip().str.upper()
    lbl = lbl.drop_duplicates(subset=["as_of", "exchange", "ticker"], keep="first").reset_index(drop=True)

    min_as_of = min(lbl["as_of"])
    max_as_of = max(lbl["as_of"])
    load_start = min_as_of - timedelta(days=price_lookback_days)

    # Default Phase 1 loaders when inputs are not explicitly injected
    if ohlcv is None:
        ohlcv = load_full_market(load_start, max_as_of, data_dir=DEFAULT_DATA_DIR)
    if delisted_ohlcv is None:
        delisted_ohlcv = _load_delisted_ohlcv(load_start, max_as_of)
    if benchmark_ohlcv is None:
        benchmark_ohlcv = _load_benchmark_ohlcv(load_start, max_as_of)
    if events is None:
        events = pd.read_csv(DEFAULT_EVENTS_PATH, dtype=str).fillna("") if DEFAULT_EVENTS_PATH.exists() else pd.DataFrame()
    if financials is None:
        financials = pd.read_csv(DEFAULT_FINANCIALS_PATH) if DEFAULT_FINANCIALS_PATH.exists() else pd.DataFrame()
    if lists is None:
        lists = load_lists(DEFAULT_LISTS_PATH)
    if universe_history is None:
        universe_history = load_universe_history(DEFAULT_UNIVERSE_HISTORY_PATH) if DEFAULT_UNIVERSE_HISTORY_PATH.exists() else pd.DataFrame()

    combined_ohlcv = _combine_ohlcv(ohlcv, delisted_ohlcv, benchmark_ohlcv)
    by_ex_tk_vf, by_tk_vf = _build_valid_from_lookup(universe_history)

    # Pre-split index rows for fast per-date slicing
    index_set = set(INDEX_TICKERS)
    index_ohlcv = combined_ohlcv.loc[combined_ohlcv["ticker"].isin(index_set)].copy()
    stock_ohlcv = combined_ohlcv.loc[~combined_ohlcv["ticker"].isin(index_set)].copy()

    out_frames: list[pd.DataFrame] = []
    dropped_total = 0
    dropped_by_ex: dict[str, int] = {}
    missing_tickers: set[str] = set()
    kept_tickers: set[str] = set()
    quarter_stats: list[dict[str, Any]] = []

    for as_of_d, day_lbl in lbl.groupby("as_of", sort=True):
        day_lbl = day_lbl.reset_index(drop=True)
        day_tickers = set(day_lbl["ticker"].tolist())
        win_start_ts = pd.Timestamp(as_of_d - timedelta(days=price_lookback_days))
        as_of_ts = pd.Timestamp(as_of_d)

        # Strictly slice OHLCV to [as_of - lookback, as_of] -> zero look-ahead by construction
        s_mask = (
            (stock_ohlcv["date"] >= win_start_ts)
            & (stock_ohlcv["date"] <= as_of_ts)
            & stock_ohlcv["ticker"].isin(day_tickers)
        )
        s_win = stock_ohlcv.loc[s_mask]

        sess_counts = s_win.groupby("ticker").size() if not s_win.empty else pd.Series(dtype="int64")
        valid_price_tickers = set(sess_counts.loc[sess_counts >= min_price_sessions].index.tolist())

        kept_mask = day_lbl["ticker"].isin(valid_price_tickers)
        dropped_day = day_lbl.loc[~kept_mask]
        kept_day = day_lbl.loc[kept_mask].copy().reset_index(drop=True)

        dropped_total += int(len(dropped_day))
        for ex_k, cnt in dropped_day["exchange"].value_counts().items():
            dropped_by_ex[str(ex_k)] = dropped_by_ex.get(str(ex_k), 0) + int(cnt)
        missing_tickers.update(dropped_day["ticker"].tolist())
        kept_tickers.update(kept_day["ticker"].tolist())

        # Record per-(exchange, quarter) coverage stats for audit
        for ex_k, grp_all in day_lbl.groupby("exchange", sort=True):
            grp_kept = kept_day.loc[kept_day["exchange"] == ex_k]
            pos_kept = 0
            if not grp_kept.empty and "newly_added_next" in grp_kept.columns:
                excl_s = grp_kept["exclusion_reason"].fillna("").astype(str) if "exclusion_reason" in grp_kept.columns else pd.Series("", index=grp_kept.index)
                elig_s = grp_kept["eligible"].astype(bool) if "eligible" in grp_kept.columns else pd.Series(True, index=grp_kept.index)
                vp = grp_kept.loc[(excl_s == "") & elig_s]
                if not vp.empty:
                    pos_kept = int(pd.to_numeric(vp["newly_added_next"], errors="coerce").fillna(0).sum())
            quarter_stats.append(
                {
                    "exchange": str(ex_k),
                    "quarter": _quarter_label(as_of_d),
                    "as_of": as_of_d.isoformat(),
                    "rows_in": int(len(grp_all)),
                    "rows_kept": int(len(grp_kept)),
                    "dropped_missing_price": int(len(grp_all) - len(grp_kept)),
                    "newly_added_positives_kept": pos_kept,
                }
            )

        if kept_day.empty:
            continue

        # Attach exchange from labels for the window so exchange transfers after as_of can never leak
        s_valid = s_win.loc[s_win["ticker"].isin(valid_price_tickers)].copy()
        ex_map_day = dict(zip(kept_day["ticker"], kept_day["exchange"]))
        s_valid["exchange"] = s_valid["ticker"].map(ex_map_day)

        i_mask = (index_ohlcv["date"] >= win_start_ts) & (index_ohlcv["date"] <= as_of_ts)
        i_win = index_ohlcv.loc[i_mask]
        ohlcv_win = pd.concat([s_valid, i_win], ignore_index=True) if not i_win.empty else s_valid

        # Reuse risk/metrics.py directly (zero copy!)
        metrics_df, _ = compute_ohlcv_live_metrics(ohlcv_win, risk_cfg=r_cfg, universe_cfg=u_cfg)
        metrics_df = metrics_df.sort_values(["ticker", "date"], kind="mergesort")

        # Tradability / free-float proxy: fraction of last N printed sessions with volume > 0
        nz_tail = metrics_df.groupby("ticker", sort=False).tail(nz_vol_window)
        pct_nz_map = (
            nz_tail.assign(_nz=(pd.to_numeric(nz_tail["volume"], errors="coerce").fillna(0.0) > 0.0).astype(float))
            .groupby("ticker", sort=False)["_nz"]
            .mean()
            .to_dict()
        )

        snap = metrics_df.groupby("ticker", sort=False).tail(1).copy().reset_index(drop=True)
        last_trade_dates = pd.to_datetime(snap["date"]).dt.date
        snap["days_since_last_trade"] = [(as_of_d - d).days for d in last_trade_dates]
        snap["pct_nonzero_vol_20d"] = snap["ticker"].map(lambda tk: float(pct_nz_map.get(tk, np.nan)))

        # Compute cross-sectional risk_score and risk_tier per exchange on active common stocks at as_of
        # via risk/scoring.py (reused, no copy). Per-exchange ranking matches training decision dates
        # (where each exchange has its own announce date) and prevents cross-exchange / non-common skew.
        snap_for_score = snap.copy()
        snap_for_score["date"] = as_of_ts
        scored_parts: list[pd.DataFrame] = []
        for _, ex_snap in snap_for_score.groupby("exchange", sort=True):
            common_mask = ex_snap["ticker"].map(lambda tk: _is_common_stock(str(tk), label_cfg))
            if common_mask.any():
                scored_parts.append(compute_risk_scores(ex_snap.loc[common_mask].copy(), risk_cfg=r_cfg))
            if (~common_mask).any():
                scored_parts.append(compute_risk_scores(ex_snap.loc[~common_mask].copy(), risk_cfg=r_cfg))
        scored = (
            pd.concat(scored_parts, ignore_index=True)
            if scored_parts
            else compute_risk_scores(snap_for_score, risk_cfg=r_cfg)
        )

        market_cols = [
            "ticker",
            "vol_20d",
            "adtv_20d_bn_vnd",
            "amihud_20d",
            "floor_streak",
            "floor_days_60d",
            "max_drawdown_250d",
            "beta_120d",
            "close",
            "adj_close",
            "vol_60d",
            "drawdown_pct",
            "days_to_liquidate",
            "pct_nonzero_vol_20d",
            "days_since_last_trade",
            "risk_score",
            "risk_tier",
        ]
        market_part = scored[market_cols].copy()

        kept_tickers_list = kept_day["ticker"].tolist()

        # Disclosure window counts + latest status flags (strictly event_date <= as_of)
        disc_part = _compute_disclosure_features_at(
            events,
            as_of_d,
            kept_tickers_list,
            windows=disc_windows,
            event_types=event_types,
            status_lookback_days=status_lookback_days,
            status_event_types=status_event_types,
        )

        # Financials strictly filtered by public_date <= as_of (Review Focus 2)
        fin_known = financials_known_at(financials, as_of=as_of_d) if financials is not None and not financials.empty else pd.DataFrame()
        fin_part = _compute_financial_features_at(fin_known, kept_tickers_list, fin_windows)

        # Listing age, other-exchange list flag, and 8-quarter list membership history (Review Focus 1)
        other_list_sets: dict[str, set[str]] = {}
        times_on_list_by_ex: dict[str, dict[str, int]] = {}
        for ex_k in kept_day["exchange"].unique():
            other_exchanges = [e for e in configured_exchanges if e != ex_k]
            other_set: set[str] = set()
            for oe in other_exchanges:
                other_set.update(ineligible_at(lists, as_of=as_of_d, exchange=oe))
            other_list_sets[ex_k] = other_set
            times_on_list_by_ex[ex_k] = _times_on_list_counts(lists, as_of_d, ex_k, list_history_quarters)

        meta_part = pd.DataFrame(
            {
                "as_of": [as_of_d] * len(kept_day),
                "exchange": kept_day["exchange"].tolist(),
                "ticker": kept_tickers_list,
                "days_since_listing": [
                    _days_since_listing_at(as_of_d, ex_k, tk, by_ex_tk_vf, by_tk_vf)
                    for ex_k, tk in zip(kept_day["exchange"], kept_tickers_list)
                ],
                "on_other_exchange_list": [
                    1 if tk in other_list_sets[ex_k] else 0
                    for ex_k, tk in zip(kept_day["exchange"], kept_tickers_list)
                ],
                "times_on_list_8q": [
                    int(times_on_list_by_ex[ex_k].get(tk, 0))
                    for ex_k, tk in zip(kept_day["exchange"], kept_tickers_list)
                ],
            }
        )

        day_frame = (
            meta_part[["as_of", "exchange", "ticker"]]
            .merge(market_part, on="ticker", how="left")
            .merge(disc_part, on="ticker", how="left")
            .merge(fin_part, on="ticker", how="left")
            .merge(
                meta_part[["ticker", "days_since_listing", "on_other_exchange_list", "times_on_list_8q"]],
                on="ticker",
                how="left",
            )
        )
        out_frames.append(day_frame)

    if out_frames:
        result = pd.concat(out_frames, ignore_index=True)
        result = result.sort_values(["as_of", "exchange", "ticker"], kind="mergesort").reset_index(drop=True)
    else:
        result = pd.DataFrame(columns=["as_of", "exchange", "ticker"])

    if audit is not None:
        rows_in = int(len(lbl))
        rows_out = int(len(result))
        feature_cols = [c for c in result.columns if c not in ("as_of", "exchange", "ticker")]

        # Join back kept keys onto labels to report kept positives accurately
        kept_keys = result[["as_of", "exchange", "ticker"]].copy() if not result.empty else pd.DataFrame(columns=["as_of", "exchange", "ticker"])
        merged_lbl = lbl.merge(kept_keys.assign(_kept=True), on=["as_of", "exchange", "ticker"], how="left")
        merged_lbl["_kept"] = merged_lbl["_kept"].fillna(False)

        excl_col = merged_lbl["exclusion_reason"].fillna("").astype(str) if "exclusion_reason" in merged_lbl.columns else pd.Series("", index=merged_lbl.index)
        elig_col = merged_lbl["eligible"].astype(bool) if "eligible" in merged_lbl.columns else pd.Series(True, index=merged_lbl.index)
        vp_all = merged_lbl.loc[(excl_col == "") & elig_col]
        vp_kept = vp_all.loc[vp_all["_kept"]]
        vs_all = merged_lbl.loc[(excl_col == "") & (~elig_col)]
        vs_kept = vs_all.loc[vs_all["_kept"]]

        pos_add_kept = (
            int(pd.to_numeric(vp_kept["newly_added_next"], errors="coerce").fillna(0).sum())
            if (not vp_kept.empty and "newly_added_next" in vp_kept.columns)
            else 0
        )
        pos_rem_kept = (
            int(pd.to_numeric(vs_kept["removed_next"], errors="coerce").fillna(0).sum())
            if (not vs_kept.empty and "removed_next" in vs_kept.columns)
            else 0
        )

        audit.clear()
        audit.update(
            {
                "rows_in": rows_in,
                "rows_out": rows_out,
                "dropped_missing_price": dropped_total,
                "kept_rate": round(rows_out / rows_in, 6) if rows_in > 0 else 0.0,
                "eligible_valid_rows_in": int(len(vp_all)),
                "eligible_valid_rows_kept": int(len(vp_kept)),
                "eligible_newly_added_positives_kept": pos_add_kept,
                "ineligible_valid_rows_in": int(len(vs_all)),
                "ineligible_valid_rows_kept": int(len(vs_kept)),
                "ineligible_removed_positives_kept": pos_rem_kept,
                "tickers_with_price_history_count": len(kept_tickers),
                "tickers_missing_price_history_count": len(missing_tickers - kept_tickers),
                "tickers_missing_price_history": sorted(missing_tickers - kept_tickers),
                "dropped_by_exchange": {k: int(v) for k, v in sorted(dropped_by_ex.items())},
                "feature_columns_count": len(feature_cols),
                "feature_columns": feature_cols,
                "free_float_proxy_note": (
                    "Direct free-float % is unavailable in free Phase 1 datasets; "
                    "adtv_20d_bn_vnd, days_to_liquidate, and pct_nonzero_vol_20d serve as causal tradability proxies."
                ),
                "by_exchange_quarter": quarter_stats,
            }
        )

    return result


def save_features(features: pd.DataFrame, path: Path | str = DEFAULT_FEATURES_PATH) -> Path:
    """Atomically write the feature matrix to Parquet (zstd compression)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        features.to_parquet(tmp, index=False, engine="pyarrow", compression="zstd")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return target


def run_build_features(
    *,
    labels_path: Path | str = DEFAULT_LABELS_PATH,
    output_path: Path | str = DEFAULT_FEATURES_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    config_path: Path | str | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """End-to-end rerunnable Task 2 builder consuming Task 1 labels and Phase 1 datasets."""
    cfg = load_marginability_config(config_path)
    labels = load_labels(labels_path)
    audit_dict: dict[str, Any] = {}
    features = build_features(labels, cfg=cfg, audit=audit_dict)
    save_features(features, output_path)
    # Persist compact audit summary (omit full 480-ticker list from JSON bloat while keeping counts + sample)
    audit_for_json = dict(audit_dict)
    missing_list = audit_for_json.pop("tickers_missing_price_history", [])
    audit_for_json["tickers_missing_price_history_sample"] = missing_list[:25]
    write_audit_section("features", audit_for_json, audit_path)
    return features, audit_dict


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build point-in-time marginability features (Phase 2 Task 2).")
    parser.add_argument("--labels", default=str(DEFAULT_LABELS_PATH), help="Path to marginability_labels.csv")
    parser.add_argument("--output", default=str(DEFAULT_FEATURES_PATH), help="Output features Parquet path")
    parser.add_argument("--audit", default=str(DEFAULT_AUDIT_PATH), help="Output audit JSON path")
    parser.add_argument("--config", default=None, help="Optional path to marginability_model.yml")
    args = parser.parse_args(list(argv) if argv is not None else None)

    features, audit = run_build_features(
        labels_path=args.labels,
        output_path=args.output,
        audit_path=args.audit,
        config_path=args.config,
    )
    print(
        f"Built {len(features)} feature rows ({audit['feature_columns_count']} features) -> {args.output} "
        f"(rows_in={audit['rows_in']}, dropped_missing_price={audit['dropped_missing_price']}, "
        f"eligible_kept={audit['eligible_valid_rows_kept']}, "
        f"newly_added_kept={audit['eligible_newly_added_positives_kept']}, "
        f"removed_kept={audit['ineligible_removed_positives_kept']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

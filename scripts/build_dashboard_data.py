"""End-to-end deterministic builder for `web/public/data/dashboard_bundle.json`,
`docs/validation_report.md`, and `output_reports/briefs/latest_brief.html`.

Strictly complies with `docs/data_contract.md` and enforces zero look-ahead bias.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from brief.build_brief import INDEX_DISPLAY_NAMES, build_morning_briefs
from data_loader import validate_price_frame
from ingestion.broker_margin_debt import load_broker_margin_summary
from ingestion.update_ohlcv_incremental import is_data_stale, last_completed_session_date
from risk.config import load_alerts_config, load_risk_config, load_universe_config
from risk.loan_book import generate_synthetic_loan_book
from risk.marginability.score import build_marginability_bundle_payload
from risk.marginability.train import (
    DEFAULT_EVAL_PATH,
    DEFAULT_MODEL_PATH,
    update_validation_report_marginability_section,
)
from risk.metrics import (
    INDEX_TICKERS,
    LIVE_EW_CODE,
    LIVE_UNIVERSE_LABEL,
    compute_point_in_time_metrics,
    load_ohlcv_long,
    ohlcv_to_wide,
)
from risk.scoring import build_scorecard_records, compute_risk_scores, generate_alerts
from risk.stress_test import run_canonical_stress_tests
from risk.validation import (
    build_clean_adj_levels,
    run_survivorship_study,
    run_walkforward_validation,
    write_validation_report,
)


def _pct_change_over(series: pd.Series, lookback: int) -> float:
    if len(series) <= lookback:
        return 0.0
    curr = float(series.iloc[-1])
    prev = float(series.iloc[-1 - lookback])
    if prev <= 0 or not np.isfinite(prev) or not np.isfinite(curr):
        return 0.0
    return round(((curr / prev) - 1.0) * 100.0, 2)


def _ytd_change(series: pd.Series) -> float:
    if series.empty:
        return 0.0
    last_dt = series.index[-1]
    prev_year = series.loc[series.index.year < last_dt.year]
    base = float(prev_year.iloc[-1]) if not prev_year.empty else float(series.iloc[0])
    curr = float(series.iloc[-1])
    if base <= 0:
        return 0.0
    return round(((curr / base) - 1.0) * 100.0, 2)


def _build_factor_heatmap(scorecard: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Build 3x3 Volatility x Liquidity factor heatmap matching `docs/data_contract.md`."""
    rows = ["Low Vol", "Mid Vol", "High Vol"]
    cols = ["High Liq", "Mid Liq", "Low Liq"]

    df = pd.DataFrame(scorecard)
    if df.empty:
        return {"rows": rows, "cols": cols, "cells": []}

    vol_q1, vol_q2 = df["vol_20d"].quantile([1 / 3, 2 / 3]).to_list()
    liq_q1, liq_q2 = df["adtv_20d_bn_vnd"].quantile([1 / 3, 2 / 3]).to_list()

    def _vol_bucket(v: float) -> str:
        if v <= vol_q1:
            return "Low Vol"
        if v <= vol_q2:
            return "Mid Vol"
        return "High Vol"

    def _liq_bucket(adtv: float) -> str:
        if adtv >= liq_q2:
            return "High Liq"
        if adtv >= liq_q1:
            return "Mid Liq"
        return "Low Liq"

    df["vol_bucket"] = df["vol_20d"].map(_vol_bucket)
    df["liq_bucket"] = df["adtv_20d_bn_vnd"].map(_liq_bucket)

    cells: List[Dict[str, Any]] = []
    for r in rows:
        for c in cols:
            sub = df.loc[(df["vol_bucket"] == r) & (df["liq_bucket"] == c)]
            cells.append(
                {
                    "row": r,
                    "col": c,
                    "count": int(len(sub)),
                    "avg_change_1d_pct": round(float(sub["change_1d_pct"].mean()), 2) if not sub.empty else 0.0,
                    "avg_risk_score": round(float(sub["risk_score"].mean()), 2) if not sub.empty else 0.0,
                    "tickers": sub.sort_values("risk_score", ascending=False)["ticker"].tolist(),
                }
            )
    return {"rows": rows, "cols": cols, "cells": cells}


def _build_sectors(scorecard: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    df = pd.DataFrame(scorecard)
    if df.empty:
        return []
    out: List[Dict[str, Any]] = []
    for sector, grp in df.groupby("sector"):
        top_row = grp.sort_values("risk_score", ascending=False).iloc[0]
        out.append(
            {
                "sector": str(sector),
                "ticker_count": int(len(grp)),
                "change_1d_pct": round(float(grp["change_1d_pct"].mean()), 2),
                "change_5d_pct": round(float(grp["change_5d_pct"].mean()), 2),
                "change_1m_pct": round(float(grp["change_1m_pct"].mean()), 2),
                "avg_risk_score": round(float(grp["risk_score"].mean()), 2),
                "avg_vol_20d": round(float(grp["vol_20d"].mean()), 2),
                "avg_margin_ratio": round(float(grp["suggested_margin_ratio"].mean()), 1),
                "top_risk_ticker": str(top_row["ticker"]),
            }
        )
    out.sort(key=lambda s: s["avg_risk_score"], reverse=True)
    return out


def json_safe(value: Any) -> Any:
    """Recursively convert NaN/Inf floats (incl. numpy) to None and numpy scalars to Python types."""
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


def maybe_merge_live(
    csv_path: Path | str = PROJECT_ROOT / "hnx30_daily_prices.csv",
    bronze_dir: Path | str = PROJECT_ROOT / "data" / "bronze_ohlcv",
    dry_run: bool = False,
    allow_ca_rescale: bool = False,
) -> Any:
    """Append verified live Bronze closes to the history CSV (no-op when no partitions/new dates).

    The CSV is only rewritten when at least one new trading date passes every guardrail in
    `ingestion/merge_eod.py` (unit check, overlap continuity, benchmark + coverage gate).
    """
    from ingestion.merge_eod import format_report, merge_live_into_csv

    report = merge_live_into_csv(csv_path, bronze_dir, dry_run=dry_run, allow_ca_rescale=allow_ca_rescale)
    print(format_report(report))
    return report


DEFAULT_CSV_PATH = PROJECT_ROOT / "hnx30_daily_prices.csv"
DEFAULT_OHLCV_PATH = PROJECT_ROOT / "data" / "vn_market_ohlcv.csv.gz"
DEFAULT_DELISTED_OHLCV_PATH = PROJECT_ROOT / "data" / "delisted_ohlcv.csv.gz"
DEFAULT_BUNDLE_PATH = PROJECT_ROOT / "web" / "public" / "data" / "dashboard_bundle.json"
DEFAULT_REPORT_PATH = PROJECT_ROOT / "docs" / "validation_report.md"
DEFAULT_BRIEF_PATH = PROJECT_ROOT / "output_reports" / "briefs" / "latest_brief.html"


def resolve_build_run_id(
    env: Optional[Mapping[str, str]] = None,
    repo_root: Path = PROJECT_ROOT,
) -> str:
    """Resolve an honest build identifier from GITHUB_RUN_ID, git HEAD short SHA, or 'unknown'."""
    src = os.environ if env is None else env
    gh_id = str(src.get("GITHUB_RUN_ID", "")).strip()
    if gh_id:
        attempt = str(src.get("GITHUB_RUN_ATTEMPT", "")).strip()
        return f"gha-{gh_id}-a{attempt}" if attempt and attempt != "1" else f"gha-{gh_id}"
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        sha = proc.stdout.strip()
        if proc.returncode == 0 and sha:
            return f"git-{sha}"
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _read_crawl_audit(audit_path: Optional[Path]) -> Optional[Dict[str, Any]]:
    if audit_path is None or not audit_path.exists():
        return None
    try:
        data = json.loads(audit_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def build_pipeline_telemetry(
    *,
    as_of_str: str,
    build_run_id: str,
    audit_path: Optional[Path],
    total_obs: int,
    quarantine_rows: Optional[int],
    quarantine_repaired: Optional[int],
    quarantine_sample: List[Dict[str, Any]],
    measured_steps: Sequence[Dict[str, Any]],
    band_anomalies: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build honest PIPE telemetry from real artifacts (audit JSON, env/git run id, measured timings).

    Anything that cannot be verified from a real artifact or measured in this process is recorded
    as 'unknown' / None — never fabricated as SUCCESS or 100%.
    """
    audit = _read_crawl_audit(audit_path)
    audit_meta: Dict[str, Any]
    if audit is not None:
        inc = audit.get("last_incremental_update") if isinstance(audit.get("last_incremental_update"), dict) else None
        if inc is not None:
            rejected_map = inc.get("rejected") if isinstance(inc.get("rejected"), dict) else {}
            status_counts = inc.get("status_counts") if isinstance(inc.get("status_counts"), dict) else {}
            total_attempted = sum(int(v) for v in status_counts.values() if isinstance(v, (int, float)))
            rows_in = inc.get("rows_before")
            rows_out = inc.get("rows_after")
            dur = inc.get("seconds")
            bronze_date = str(inc.get("new_last_date") or inc.get("eod_cutoff_date") or as_of_str)
            ran_at = str(inc.get("ran_at_utc") or "").strip()
            bronze_run_id = f"inc-{ran_at}" if ran_at else (build_run_id if build_run_id != "unknown" else "unknown")
            if len(rejected_map) > 0:
                bronze_status = "FAILED" if (total_attempted > 0 and len(rejected_map) >= total_attempted) else "DEGRADED"
            elif isinstance(rows_out, (int, float)) and rows_out > 0:
                bronze_status = "SUCCESS"
            else:
                bronze_status = "unknown"
            inc_rejected_count = len(rejected_map)
        else:
            dropped = audit.get("dropped_symbols") if isinstance(audit.get("dropped_symbols"), dict) else {}
            rows_out = audit.get("rows")
            rows_rej = audit.get("rows_rejected")
            rows_in = (int(rows_out) + int(rows_rej)) if isinstance(rows_out, int) and isinstance(rows_rej, int) else None
            dur = audit.get("crawl_seconds")
            dr = audit.get("date_range") if isinstance(audit.get("date_range"), list) else []
            bronze_date = str(dr[-1]) if dr else as_of_str
            gen_at = str(audit.get("generated_at_utc") or "").strip()
            bronze_run_id = f"crawl-{gen_at}" if gen_at else "unknown"
            if dropped:
                bronze_status = "DEGRADED"
            elif isinstance(rows_out, int) and rows_out > 0:
                bronze_status = "SUCCESS"
            else:
                bronze_status = "unknown"
            inc_rejected_count = len(dropped)
            status_counts = {}

        bronze_q = (
            int(audit["rows_rejected"])
            if isinstance(audit.get("rows_rejected"), int)
            else quarantine_rows
        )
        bronze_run = {
            "run_id": bronze_run_id,
            "date": bronze_date,
            "step": "bronze_ingest",
            "rows_in": int(rows_in) if isinstance(rows_in, (int, float)) else None,
            "rows_out": int(rows_out) if isinstance(rows_out, (int, float)) else None,
            "rows_quarantined": int(bronze_q) if bronze_q is not None else None,
            "duration_s": round(float(dur), 2) if isinstance(dur, (int, float)) else None,
            "status": bronze_status,
        }
        audit_meta = {
            "available": True,
            "source_file": audit_path.name if audit_path is not None else "unknown",
            "build_run_id": build_run_id,
            "generated_at_utc": audit.get("generated_at_utc") or "unknown",
            "last_incremental_ran_at_utc": (inc or {}).get("ran_at_utc") or "unknown",
            "symbols_requested": audit.get("symbols_requested"),
            "symbols_kept": audit.get("symbols_kept"),
            "rows_by_source": audit.get("rows_by_source") or {},
            "rows_rejected": audit.get("rows_rejected"),
            "rows_repaired_from_vndirect": audit.get("rows_repaired_from_vndirect"),
            "incremental_rejected_tickers": inc_rejected_count,
            "incremental_status_counts": status_counts,
        }
    else:
        bronze_run = {
            "run_id": "unknown",
            "date": "unknown",
            "step": "bronze_ingest",
            "rows_in": None,
            "rows_out": None,
            "rows_quarantined": None,
            "duration_s": None,
            "status": "unknown",
        }
        audit_meta = {
            "available": False,
            "source_file": audit_path.name if audit_path is not None else "unknown",
            "build_run_id": build_run_id,
            "generated_at_utc": "unknown",
            "last_incremental_ran_at_utc": "unknown",
            "incremental_rejected_tickers": None,
        }

    runs: List[Dict[str, Any]] = [bronze_run]
    for s in measured_steps:
        if "status" in s and s["status"] is not None:
            st = str(s["status"])
        elif "ok" in s:
            st = "SUCCESS" if bool(s["ok"]) else "FAILED"
        else:
            st = "unknown"
        runs.append(
            {
                "run_id": str(s.get("run_id") or build_run_id),
                "date": str(s.get("date") or as_of_str),
                "step": str(s["step"]),
                "rows_in": s.get("rows_in"),
                "rows_out": s.get("rows_out"),
                "rows_quarantined": s.get("rows_quarantined"),
                "duration_s": round(float(s["duration_s"]), 2) if isinstance(s.get("duration_s"), (int, float)) else None,
                "status": st,
            }
        )

    known_runs = [r for r in runs if str(r["status"]).lower() != "unknown"]
    unknown_steps = len(runs) - len(known_runs)
    success_steps = sum(1 for r in known_runs if r["status"] == "SUCCESS")
    success_rate_pct = round((success_steps / len(runs)) * 100.0, 1) if known_runs else None

    durations = [float(r["duration_s"]) for r in runs if isinstance(r["duration_s"], (int, float))]
    avg_duration_s = round(float(np.mean(durations)), 2) if durations else None

    summary: Dict[str, Any] = {
        "success_rate_pct": success_rate_pct,
        "known_steps": len(known_runs),
        "unknown_steps": unknown_steps,
        "total_steps": len(runs),
        "avg_duration_s": avg_duration_s,
        "total_rows_processed": int(total_obs),
        "total_quarantined": int(quarantine_rows) if quarantine_rows is not None else 0,
    }
    if quarantine_repaired is not None:
        summary["total_repaired"] = int(quarantine_repaired)

    payload: Dict[str, Any] = {
        "runs": runs,
        "quarantine_sample": quarantine_sample,
        "summary": summary,
        "audit": audit_meta,
    }
    if band_anomalies is not None:
        payload["band_anomalies"] = band_anomalies
    return payload


def _index_entry(code: str, name: str, series: pd.Series) -> Dict[str, Any]:
    s = pd.to_numeric(series, errors="coerce").dropna()
    return {
        "code": code,
        "name": name,
        "close": round(float(s.iloc[-1]), 2),
        "change_1d_pct": _pct_change_over(s, 1),
        "change_5d_pct": _pct_change_over(s, 5),
        "change_1m_pct": _pct_change_over(s, 21),
        "change_ytd_pct": _ytd_change(s),
    }


def _build_breadth(scorecard: List[Dict[str, Any]]) -> Dict[str, Any]:
    tier_counts = {t: 0 for t in ("A", "B", "C", "D", "E")}
    for r in scorecard:
        tier_counts[r["risk_tier"]] = tier_counts.get(r["risk_tier"], 0) + 1
    return {
        "advances": sum(1 for r in scorecard if r["change_1d_pct"] > 0.001),
        "declines": sum(1 for r in scorecard if r["change_1d_pct"] < -0.001),
        "unchanged": sum(1 for r in scorecard if abs(r["change_1d_pct"]) <= 0.001),
        "ceiling_count": sum(1 for r in scorecard if r["is_ceiling_close"]),
        "floor_count": sum(1 for r in scorecard if r["is_floor_close"]),
        "avg_risk_score": round(float(np.mean([r["risk_score"] for r in scorecard])), 2),
        "high_risk_count": sum(1 for r in scorecard if r["risk_score"] >= 75.0 or r["risk_tier"] in ("D", "E")),
        "tier_counts": tier_counts,
    }


def _series_points(series: pd.Series, ndigits: int = 2) -> List[Dict[str, Any]]:
    s = pd.to_numeric(series, errors="coerce").dropna()
    return [
        {"time": pd.Timestamp(d).strftime("%Y-%m-%d"), "value": round(float(v), ndigits)}
        for d, v in zip(s.index, s.to_numpy(dtype=float))
        if np.isfinite(v)
    ]


def _build_ticker_risk_history(
    scored_df: pd.DataFrame, dates: pd.Index, ndigits: int = 2
) -> Dict[str, List[Dict[str, Any]]]:
    sub = scored_df.loc[scored_df["date"].isin(set(dates))].sort_values(["ticker", "date"])
    out: Dict[str, List[Dict[str, Any]]] = {}
    for tk, grp in sub.groupby("ticker"):
        times = grp["date"].dt.strftime("%Y-%m-%d").to_list()
        rs = grp["risk_score"].round(ndigits).to_list()
        dd = grp["drawdown_pct"].fillna(0.0).round(ndigits).to_list()
        v20 = grp["vol_20d"].fillna(0.0).round(ndigits).to_list()
        out[str(tk)] = [
            {"time": t, "risk_score": a, "drawdown_pct": b, "vol_20d": c} for t, a, b, c in zip(times, rs, dd, v20)
        ]
    return out


def _build_ohlcv_recent(ohlcv_long: pd.DataFrame, dates: pd.Index, tickers: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """Last N sessions of RAW traded OHLC + order-matched volume per ticker (TradingView candles)."""
    sub = ohlcv_long.loc[ohlcv_long["date"].isin(set(dates)) & ohlcv_long["ticker"].isin(set(tickers))]
    sub = sub.sort_values(["ticker", "date"])
    out: Dict[str, List[Dict[str, Any]]] = {}
    for tk, grp in sub.groupby("ticker"):
        rows = []
        for d, o, h, lo, c, v in zip(
            grp["date"].dt.strftime("%Y-%m-%d"), grp["open"], grp["high"], grp["low"], grp["close"], grp["volume"]
        ):
            if not all(np.isfinite(x) for x in (o, h, lo, c)):
                continue
            rows.append(
                {
                    "time": d,
                    "open": round(float(o), 2),
                    "high": round(float(h), 2),
                    "low": round(float(lo), 2),
                    "close": round(float(c), 2),
                    "volume": int(v) if np.isfinite(v) else 0,
                }
            )
        out[str(tk)] = rows
    return out


def _load_quarantine_sample(path: Path, run_date: str, limit: int = 25) -> tuple[List[Dict[str, Any]], int, int]:
    """Real OHLC rows rejected by the crawler's validator and repaired from the VNDirect fallback."""
    if not path.exists():
        return [], 0, 0
    q = pd.read_csv(path)
    if q.empty:
        return [], 0, 0
    repaired_col = q.get("repaired_from_fallback", pd.Series(False, index=q.index))
    repaired = repaired_col.astype(str).str.lower().isin({"true", "1"})
    q = q.assign(_repaired=repaired).sort_values(["date", "ticker"], ascending=[False, True])
    sample = [
        {
            "source_table": f"bronze.{r['source']}_ohlcv" if "source" in q.columns else "bronze.ohlcv",
            "key": f"{r['ticker']}|{r['date']}",
            "check_name": str(r.get("reason", "ohlc_sanity")),
            "observed_value": f"O {r['open']} H {r['high']} L {r['low']} C {r['close']}",
            "run_date": run_date,
            "exchange": str(r.get("exchange", "")),
            "repaired_from_fallback": bool(r["_repaired"]),
        }
        for _, r in q.head(limit).iterrows()
    ]
    return sample, int(len(q)), int(repaired.sum())


def _summarize_band_anomalies(metrics_df: pd.DataFrame, outlier_abs: float) -> Dict[str, Any]:
    """Counts of raw moves beyond the stock's exchange band (never treated as floors/ceilings)."""
    anom = metrics_df.loc[metrics_df["price_anomaly"].astype(str) != ""]
    counts = anom["price_anomaly"].value_counts().to_dict()
    transfer = (
        anom.loc[anom["price_anomaly"] == "venue_band_or_transfer"].groupby("ticker").size().sort_values(ascending=False)
    )
    transfer_txt = ", ".join(f"{tk} ({n})" for tk, n in transfer.head(8).items()) or "none"
    unadj = anom.loc[anom["price_anomaly"] == "unadjusted_outlier"].sort_values("date")
    m_sorted = metrics_df.sort_values(["ticker", "date"])
    adj_move = (m_sorted.groupby("ticker")["adj_close"].pct_change() * 100.0).reindex(unadj.index)
    unadj_txt = (
        ", ".join(
            f"{r['ticker']} {pd.Timestamp(r['date']).strftime('%Y-%m-%d')} "
            f"(adj {adj_move.get(i, float('nan')):+.1f}% vs raw {r['raw_change_1d_pct']:+.1f}%)"
            for i, r in unadj.head(8).iterrows()
        )
        or "none"
    )
    raw_gt15 = int((metrics_df["raw_change_1d_pct"].abs() > 15.0).sum())
    return {
        "band_breach_sessions": int(len(anom)),
        "corporate_action": int(counts.get("corporate_action", 0)),
        "venue_band_or_transfer": int(counts.get("venue_band_or_transfer", 0)),
        "unadjusted_outlier": int(counts.get("unadjusted_outlier", 0)),
        "transfer_tickers": {str(k): int(v) for k, v in transfer.items()},
        "transfer_tickers_txt": transfer_txt,
        "unadjusted_txt": unadj_txt,
        "outlier_abs_pct": round(outlier_abs * 100.0, 1),
        "raw_gt15": raw_gt15,
    }


def _write_bundle(bundle: Dict[str, Any], bundle_output: Path | str) -> Path:
    out_file = Path(bundle_output)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    # NaN/Inf -> null: `JSON.parse` in the browser (and PostgREST) rejects bare NaN tokens.
    out_file.write_text(
        json.dumps(json_safe(bundle), ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        encoding="utf-8",
    )
    return out_file


TICKER_DATA_DIRNAME = "tickers"


def _write_split_bundle(bundle: Dict[str, Any], bundle_output: Path | str) -> tuple[Path, int, int]:
    """Write the lean workspace bundle + one lazily-fetched JSON file per ticker.

    The workspace only needs the index series on first paint; each ticker's full adjusted-close
    history, recent OHLCV candles and risk history live in `data/tickers/<TICKER>.json` and are
    fetched on demand by [SEC] and the comparison chart (Koyfin-style lazy loading). This keeps the
    first-load bundle well under 1 MB instead of ~10 MB.
    Returns (main bundle path, number of ticker files, total bytes of ticker files).
    """
    out_file = Path(bundle_output)
    tickers_dir = out_file.parent / TICKER_DATA_DIRNAME
    tickers_dir.mkdir(parents=True, exist_ok=True)
    for stale in tickers_dir.glob("*.json"):
        stale.unlink()

    price_series: Dict[str, Any] = dict(bundle.get("price_series", {}))
    ohlcv_recent: Dict[str, Any] = bundle.get("ohlcv_recent", {}) or {}
    risk_history: Dict[str, Any] = bundle.get("ticker_risk_history", {}) or {}

    ticker_bytes = 0
    tickers = [str(r["ticker"]) for r in bundle["scorecard"]]
    for tk in tickers:
        payload = {
            "ticker": tk,
            "price_series": price_series.pop(tk, []),
            "ohlcv_recent": ohlcv_recent.get(tk, []),
            "risk_history": risk_history.get(tk, []),
        }
        path = tickers_dir / f"{tk}.json"
        path.write_text(
            json.dumps(json_safe(payload), ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            encoding="utf-8",
        )
        ticker_bytes += path.stat().st_size

    lean = {k: v for k, v in bundle.items() if k not in ("price_series", "ohlcv_recent", "ticker_risk_history")}
    lean["price_series"] = price_series  # index series only (VNINDEX, VN30, HNXINDEX, VN100_EW)
    lean["meta"] = {
        **bundle["meta"],
        "ticker_data": {
            "path_template": f"data/{TICKER_DATA_DIRNAME}/{{ticker}}.json",
            "count": len(tickers),
            "ohlcv_recent_days": bundle["meta"].get("ohlcv_recent_days"),
            "risk_history_days": max((len(v) for v in risk_history.values()), default=0),
        },
    }
    return _write_bundle(lean, out_file), len(tickers), ticker_bytes


def build_live_dashboard_bundle(
    ohlcv_path: Path | str = DEFAULT_OHLCV_PATH,
    bundle_output: Path | str = DEFAULT_BUNDLE_PATH,
    validation_report_output: Path | str = DEFAULT_REPORT_PATH,
    latest_brief_html_output: Path | str = DEFAULT_BRIEF_PATH,
    use_llm: bool = False,
    ohlcv_recent_days: int = 250,
    risk_history_days: int = 250,
    delisted_ohlcv_path: Optional[Path | str] = DEFAULT_DELISTED_OHLCV_PATH,
) -> Dict[str, Any]:
    """`ohlcv_live` pipeline over the real HOSE + HNX OHLCV dataset (`data/vn_market_ohlcv.csv.gz`)."""
    t0 = time.perf_counter()
    ohlcv_path = Path(ohlcv_path)
    risk_cfg = load_risk_config()
    universe_cfg = load_universe_config()
    alerts_cfg = load_alerts_config()

    # Step 1: Silver - canonical long OHLCV (already validated/repaired by the crawler) + audit telemetry
    t_silver_start = time.perf_counter()
    ohlcv_long = load_ohlcv_long(ohlcv_path)
    adj_wide = ohlcv_to_wide(ohlcv_long, "adj_close")
    close_wide = ohlcv_to_wide(ohlcv_long, "close").reindex(adj_wide.index)
    as_of_ts = pd.Timestamp(adj_wide.index.max())
    as_of_str = as_of_ts.strftime("%Y-%m-%d")
    index_cols = [c for c in INDEX_TICKERS if c in adj_wide.columns]
    stock_cols = sorted(c for c in adj_wide.columns if c not in INDEX_TICKERS)
    quarantine_sample, quarantine_rows, quarantine_repaired = _load_quarantine_sample(
        ohlcv_path.with_name(ohlcv_path.name.replace(".csv.gz", "_quarantine.csv")), as_of_str
    )
    t_silver_dur = round(time.perf_counter() - t_silver_start, 3)
    total_obs = int(len(ohlcv_long))

    # Step 2: Gold - point-in-time metrics (adj_close returns, exchange-matched beta, real liquidity)
    t_gold_start = time.perf_counter()
    metrics_df, data_mode = compute_point_in_time_metrics(ohlcv_long, risk_cfg=risk_cfg, universe_cfg=universe_cfg)
    scored_df = compute_risk_scores(metrics_df, risk_cfg=risk_cfg)
    scorecard = build_scorecard_records(scored_df, as_of_date=as_of_ts, risk_cfg=risk_cfg)
    alerts = generate_alerts(scored_df, as_of_date=as_of_ts, alerts_cfg=alerts_cfg, risk_cfg=risk_cfg)
    t_gold_dur = round(time.perf_counter() - t_gold_start, 3)
    exchange_by_ticker = {str(r["ticker"]): str(r["exchange"]) for r in scorecard}
    for tk, ex in metrics_df.groupby("ticker")["exchange"].last().items():
        exchange_by_ticker.setdefault(str(tk), str(ex))

    # Step 3: Market overview - 3 real indices + equal-weight universe index from clean daily returns
    ew_ret = scored_df.groupby("date")["change_1d_pct"].mean().sort_index().fillna(0.0) / 100.0
    ew_series = (1.0 + ew_ret).cumprod() * 100.0
    ew_series.index = pd.to_datetime(ew_series.index)
    indices = [_index_entry(c, INDEX_DISPLAY_NAMES.get(c, c), adj_wide[c]) for c in index_cols]
    indices.append(_index_entry(LIVE_EW_CODE, "VN100 Equal-Wt", ew_series))
    breadth = _build_breadth(scorecard)
    sectors = _build_sectors(scorecard)
    factor_heatmap = _build_factor_heatmap(scorecard)

    # Step 4: Daily adjusted close series (indices + VN100_EW + every ticker), 2-decimal floats
    price_series: Dict[str, List[Dict[str, Any]]] = {c: _series_points(adj_wide[c]) for c in index_cols}
    price_series[LIVE_EW_CODE] = _series_points(ew_series)
    for tk in stock_cols:
        price_series[tk] = _series_points(adj_wide[tk])

    # Step 5: Recent real OHLCV candles + ticker risk history
    recent_dates = adj_wide.index[-ohlcv_recent_days:]
    ohlcv_recent = _build_ohlcv_recent(ohlcv_long, recent_dates, stock_cols)
    # Written to the lazily-loaded per-ticker files (see _write_split_bundle), not the first-paint bundle.
    ticker_risk_history = _build_ticker_risk_history(scored_df, adj_wide.index[-risk_history_days:], ndigits=1)

    # Step 6: Synthetic 5,000-account loan book & exchange-aware canonical stress tests
    t_stress_start = time.perf_counter()
    loan_book = generate_synthetic_loan_book(scorecard, risk_cfg=risk_cfg)
    outlier_abs = float(risk_cfg.get("return_outlier_abs", 0.155))
    clean_levels = build_clean_adj_levels(
        adj_wide[stock_cols],
        outlier_abs,
        close_wide=close_wide[stock_cols],
        exchange_by_ticker=exchange_by_ticker,
        risk_cfg=risk_cfg,
    )
    scenarios = run_canonical_stress_tests(
        loan_book["accounts"],
        clean_levels,
        risk_cfg=risk_cfg,
        exchange_by_ticker=exchange_by_ticker,
        universe_label=LIVE_UNIVERSE_LABEL,
    )
    stress_test_payload = {
        "book_summary": loan_book["book_summary"],
        "scenarios": scenarios,
        "loan_book_by_ticker": loan_book["loan_book_by_ticker"],
        "account_sample": loan_book["account_sample"],
    }
    t_stress_dur = round(time.perf_counter() - t_stress_start, 3)

    # Step 7: Strict monthly walk-forward validation (exchange-aware bad-event label) + survivorship study
    t_val_start = time.perf_counter()
    validation_payload = run_walkforward_validation(
        scored_df,
        adj_wide,
        risk_cfg=risk_cfg,
        benchmark_col="VNINDEX",
        close_df=close_wide,
        exchange_by_ticker=exchange_by_ticker,
    )
    survivorship_study: Optional[Dict[str, Any]] = None
    if delisted_ohlcv_path is not None and Path(delisted_ohlcv_path).exists():
        del_path = Path(delisted_ohlcv_path)
        del_ohlcv = load_ohlcv_long(del_path)
        del_audit = _read_crawl_audit(del_path.with_name("delisted_ohlcv_audit.json"))
        if not del_ohlcv.empty:
            survivorship_study = run_survivorship_study(
                current_ohlcv=ohlcv_long,
                delisted_ohlcv=del_ohlcv,
                current_validation=validation_payload,
                risk_cfg=risk_cfg,
                universe_cfg=universe_cfg,
                benchmark_col="VNINDEX",
                delisted_source=(
                    del_path.resolve().relative_to(PROJECT_ROOT).as_posix()
                    if del_path.resolve().is_relative_to(PROJECT_ROOT)
                    else del_path.name
                ),
                delisted_audit=del_audit,
            )
    t_val_dur = round(time.perf_counter() - t_val_start, 3)

    by_exchange_counts: Dict[str, int] = {}
    for r in scorecard:
        by_exchange_counts[r["exchange"]] = by_exchange_counts.get(r["exchange"], 0) + 1
    date_range = {
        "start": pd.Timestamp(adj_wide.index.min()).strftime("%Y-%m-%d"),
        "end": as_of_str,
        "trading_days": int(len(adj_wide)),
    }
    data_quality = _summarize_band_anomalies(metrics_df, outlier_abs)
    data_quality.update(quarantine_rows=quarantine_rows, quarantine_repaired=quarantine_repaired)
    write_validation_report(
        validation_payload,
        output_path=validation_report_output,
        data_mode=data_mode,
        date_range=date_range,
        universe={
            "name": LIVE_UNIVERSE_LABEL,
            "total_tickers": len(scorecard),
            "by_exchange": by_exchange_counts,
            "source": "data/vn_market_ohlcv.csv.gz",
        },
        data_quality=data_quality,
        stress_test={"book_summary": loan_book["book_summary"], "scenarios": scenarios},
        survivorship_study=survivorship_study,
    )
    if DEFAULT_EVAL_PATH.exists():
        update_validation_report_marginability_section(validation_report_output)

    marginability_payload: Optional[Dict[str, Any]] = None
    if DEFAULT_MODEL_PATH.exists():
        marginability_payload = build_marginability_bundle_payload(as_of=as_of_str)

    # Step 8: Morning Briefs (latest 5 sessions; all 3 indices + VN100_EW, real volume/52W signals)
    expected_session = last_completed_session_date(universe_cfg=universe_cfg)
    computed_is_stale = is_data_stale(as_of_str, universe_cfg=universe_cfg, last_completed=expected_session)
    exp_cfg = universe_cfg.get("expanded_universe", {})
    t_brief_start = time.perf_counter()
    briefs = build_morning_briefs(
        scored_df,
        adj_wide,
        benchmark_col="VNINDEX",
        num_days=5,
        data_mode=data_mode,
        is_stale=computed_is_stale,
        use_llm=use_llm,
        alerts_cfg=alerts_cfg,
        risk_cfg=risk_cfg,
        index_cols=index_cols,
        ew_code=LIVE_EW_CODE,
        universe_label=LIVE_UNIVERSE_LABEL,
    )
    t_brief_dur = round(time.perf_counter() - t_brief_start, 3)
    if briefs:
        brief_out = Path(latest_brief_html_output)
        brief_out.parent.mkdir(parents=True, exist_ok=True)
        brief_out.write_text(briefs[0]["html"], encoding="utf-8")

    # Step 9: Honest pipeline health telemetry (real audit JSON, GITHUB_RUN_ID / git SHA, measured timings)
    build_run_id = resolve_build_run_id()
    audit_path = ohlcv_path.with_name(ohlcv_path.name.replace(".csv.gz", "_audit.json"))
    brief_all_guarded = bool(briefs) and all(b["guarded_summary"]["guard_passed"] for b in briefs)
    brief_status = "SUCCESS" if brief_all_guarded else ("DEGRADED" if briefs else "FAILED")
    pipeline_payload = build_pipeline_telemetry(
        as_of_str=as_of_str,
        build_run_id=build_run_id,
        audit_path=audit_path,
        total_obs=total_obs,
        quarantine_rows=quarantine_rows,
        quarantine_repaired=quarantine_repaired,
        quarantine_sample=quarantine_sample,
        measured_steps=[
            {
                "step": "silver_transform",
                "rows_in": total_obs + quarantine_rows,
                "rows_out": total_obs,
                "rows_quarantined": quarantine_rows,
                "duration_s": t_silver_dur,
                "ok": total_obs > 0,
            },
            {
                "step": "gold_build",
                "rows_in": total_obs,
                "rows_out": int(len(scored_df)),
                "rows_quarantined": 0,
                "duration_s": t_gold_dur,
                "ok": len(scored_df) > 0 and len(scorecard) > 0,
            },
            {
                "step": "stress_and_validation",
                "rows_in": int(len(scored_df)),
                "rows_out": int(loan_book["book_summary"]["total_accounts"]),
                "rows_quarantined": 0,
                "duration_s": t_stress_dur + t_val_dur,
                "ok": len(scenarios) > 0 and bool(validation_payload.get("summary")),
            },
            {
                "step": "morning_brief",
                "rows_in": int(len(scorecard)),
                "rows_out": len(briefs),
                "rows_quarantined": 0,
                "duration_s": t_brief_dur,
                "status": brief_status,
            },
        ],
        band_anomalies={k: v for k, v in data_quality.items() if not k.endswith("_txt")},
    )

    bundle = {
        "meta": {
            "project_name": "VN Market Risk Platform",
            "as_of_date": as_of_str,
            "last_completed_session": expected_session.isoformat(),
            "market_timezone": str(exp_cfg.get("market_timezone", "Asia/Ho_Chi_Minh")),
            "market_close_cutoff": str(exp_cfg.get("market_close_cutoff", "15:30")),
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "build_run_id": build_run_id,
            "universe_name": LIVE_UNIVERSE_LABEL,
            "exchanges": sorted(by_exchange_counts, key=lambda ex: (ex != "HOSE", ex)),
            "tickers_by_exchange": by_exchange_counts,
            "index_codes": index_cols,
            "total_tickers": len(scorecard),
            "date_range": date_range,
            "data_mode": data_mode,
            "data_mode_note": (
                "Computed from real historical HOSE + HNX OHLCV "
                f"(data/vn_market_ohlcv.csv.gz, {date_range['start']} to {date_range['end']}). Returns, volatility, "
                "beta (HOSE vs VNINDEX, HNX vs HNXINDEX) and drawdowns use adj_close; ADTV/Amihud/volume spikes use "
                "real order-matched volume and traded value; floor/ceiling use the raw close vs each exchange band."
            ),
            "is_stale": computed_is_stale,
            "weights": {k: float(v) for k, v in risk_cfg["weights"].items()},
            "ohlcv_recent_days": int(len(recent_dates)),
        },
        "market_overview": {"indices": indices, "breadth": breadth},
        "sectors": sectors,
        "factor_heatmap": factor_heatmap,
        "scorecard": scorecard,
        "alerts": alerts,
        "price_series": price_series,
        "ohlcv_recent": ohlcv_recent,
        "ticker_risk_history": ticker_risk_history,
        "stress_test": stress_test_payload,
        "validation": validation_payload,
        "survivorship_study": survivorship_study,
        "briefs": briefs,
        "pipeline": pipeline_payload,
        "broker_margin_debt": load_broker_margin_summary(),
        "marginability": marginability_payload,
    }
    out_file, n_ticker_files, ticker_bytes = _write_split_bundle(bundle, bundle_output)

    raw_bytes = out_file.read_bytes()
    size_mb = len(raw_bytes) / (1024 * 1024)
    gz_mb = len(gzip.compress(raw_bytes, compresslevel=6)) / (1024 * 1024)
    print(
        f"[OK] Built {out_file} ({size_mb:.2f} MB, {gz_mb:.2f} MB gzip) + {n_ticker_files} lazy ticker files "
        f"({ticker_bytes / (1024 * 1024):.2f} MB) in {time.perf_counter() - t0:.2f}s | "
        f"data_mode={data_mode} | "
        f"as_of={as_of_str} | tickers={len(scorecard)} {by_exchange_counts} | indices={index_cols} | "
        f"accounts={loan_book['book_summary']['total_accounts']} | alerts={len(alerts)} | "
        f"quarantined={quarantine_rows} (repaired {quarantine_repaired})"
    )
    return bundle


def build_dashboard_bundle(
    csv_path: Path | str = DEFAULT_CSV_PATH,
    bundle_output: Path | str = DEFAULT_BUNDLE_PATH,
    validation_report_output: Path | str = DEFAULT_REPORT_PATH,
    latest_brief_html_output: Path | str = DEFAULT_BRIEF_PATH,
    use_llm: bool = False,
    ohlcv_path: Optional[Path | str] = DEFAULT_OHLCV_PATH,
) -> Dict[str, Any]:
    """Build every artifact from `data/vn_market_ohlcv.csv.gz` (`ohlcv_live`) when present, else fall back to
    the legacy close-only `hnx30_daily_prices.csv` (`eod_close_proxy`)."""
    if ohlcv_path is not None and Path(ohlcv_path).exists():
        return build_live_dashboard_bundle(
            ohlcv_path,
            bundle_output=bundle_output,
            validation_report_output=validation_report_output,
            latest_brief_html_output=latest_brief_html_output,
            use_llm=use_llm,
        )
    return build_legacy_dashboard_bundle(
        csv_path,
        bundle_output=bundle_output,
        validation_report_output=validation_report_output,
        latest_brief_html_output=latest_brief_html_output,
        use_llm=use_llm,
    )


def build_legacy_dashboard_bundle(
    csv_path: Path | str = DEFAULT_CSV_PATH,
    bundle_output: Path | str = DEFAULT_BUNDLE_PATH,
    validation_report_output: Path | str = DEFAULT_REPORT_PATH,
    latest_brief_html_output: Path | str = DEFAULT_BRIEF_PATH,
    use_llm: bool = False,
) -> Dict[str, Any]:
    """Legacy HNX30 close-only pipeline (`eod_close_proxy`)."""
    t0 = time.perf_counter()

    risk_cfg = load_risk_config()
    universe_cfg = load_universe_config()
    alerts_cfg = load_alerts_config()
    benchmark_col = str(universe_cfg.get("benchmark_index", "HNXINDEX"))

    # Step 1: Bronze -> Silver conformance & DQ quarantine
    t_silver_start = time.perf_counter()
    raw_df = pd.read_csv(csv_path, index_col="date", parse_dates=True)
    raw_df = raw_df.loc[:, ~raw_df.columns.str.contains("^Unnamed")].sort_index()
    as_of_ts = pd.Timestamp(raw_df.index.max())
    as_of_str = as_of_ts.strftime("%Y-%m-%d")

    hnx_band = float(risk_cfg["price_bands"]["HNX"])
    band_buf = float(risk_cfg.get("dq_band_breach_buffer", 0.005))
    clean_df, dq_quarantine = validate_price_frame(
        raw_df,
        price_band=hnx_band,
        band_buffer=band_buf,
        source_table="silver.fact_price_daily",
        run_date=as_of_str,
    )
    t_silver_dur = round(time.perf_counter() - t_silver_start, 3)

    stock_cols = [c for c in clean_df.columns if c != benchmark_col]
    total_obs = int(len(clean_df) * len(stock_cols))

    # Step 2: Point-in-time risk metrics & cross-sectional scoring (Gold)
    t_gold_start = time.perf_counter()
    metrics_df, data_mode = compute_point_in_time_metrics(
        clean_df,
        risk_cfg=risk_cfg,
        universe_cfg=universe_cfg,
        benchmark_col=benchmark_col,
    )
    scored_df = compute_risk_scores(metrics_df, risk_cfg=risk_cfg)
    scorecard = build_scorecard_records(scored_df, as_of_date=as_of_ts, risk_cfg=risk_cfg)
    alerts = generate_alerts(scored_df, as_of_date=as_of_ts, alerts_cfg=alerts_cfg, risk_cfg=risk_cfg)
    t_gold_dur = round(time.perf_counter() - t_gold_start, 3)

    # Step 3: Market overview (Indices + Breadth)
    hnx_series = clean_df[benchmark_col]
    ew_ret = clean_df[stock_cols].pct_change().mean(axis=1).fillna(0.0)
    ew_series = (1.0 + ew_ret).cumprod() * 100.0

    indices = [
        {
            "code": benchmark_col,
            "name": "HNX-Index",
            "close": round(float(hnx_series.iloc[-1]), 2),
            "change_1d_pct": _pct_change_over(hnx_series, 1),
            "change_5d_pct": _pct_change_over(hnx_series, 5),
            "change_1m_pct": _pct_change_over(hnx_series, 21),
            "change_ytd_pct": _ytd_change(hnx_series),
        },
        {
            "code": "HNX30_EW",
            "name": "HNX30 Equal-Wt",
            "close": round(float(ew_series.iloc[-1]), 2),
            "change_1d_pct": _pct_change_over(ew_series, 1),
            "change_5d_pct": _pct_change_over(ew_series, 5),
            "change_1m_pct": _pct_change_over(ew_series, 21),
            "change_ytd_pct": _ytd_change(ew_series),
        },
    ]

    tier_counts = {t: 0 for t in ("A", "B", "C", "D", "E")}
    for r in scorecard:
        tier_counts[r["risk_tier"]] = tier_counts.get(r["risk_tier"], 0) + 1

    breadth = {
        "advances": sum(1 for r in scorecard if r["change_1d_pct"] > 0.001),
        "declines": sum(1 for r in scorecard if r["change_1d_pct"] < -0.001),
        "unchanged": sum(1 for r in scorecard if abs(r["change_1d_pct"]) <= 0.001),
        "ceiling_count": sum(1 for r in scorecard if r["is_ceiling_close"]),
        "floor_count": sum(1 for r in scorecard if r["is_floor_close"]),
        "avg_risk_score": round(float(np.mean([r["risk_score"] for r in scorecard])), 2),
        "high_risk_count": sum(1 for r in scorecard if r["risk_score"] >= 75.0 or r["risk_tier"] in ("D", "E")),
        "tier_counts": tier_counts,
    }

    sectors = _build_sectors(scorecard)
    factor_heatmap = _build_factor_heatmap(scorecard)

    # Step 4: Full 2020-2025 daily price_series (compact 2-decimal floats)
    date_strs = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in clean_df.index]
    price_series: Dict[str, List[Dict[str, Any]]] = {}
    for col in [benchmark_col] + sorted(stock_cols):
        vals = clean_df[col].to_numpy(dtype=float)
        price_series[col] = [
            {"time": d_s, "value": round(float(v), 2)}
            for d_s, v in zip(date_strs, vals)
            if np.isfinite(v)
        ]

    # Step 5: Ticker risk history (last 250 trading days per ticker)
    last_250_dates = set(clean_df.index[-250:])
    hist_sub = scored_df.loc[scored_df["date"].isin(last_250_dates)].sort_values(["ticker", "date"])
    ticker_risk_history: Dict[str, List[Dict[str, Any]]] = {}
    for tk, grp in hist_sub.groupby("ticker"):
        ticker_risk_history[str(tk)] = [
            {
                "time": pd.Timestamp(r["date"]).strftime("%Y-%m-%d"),
                "risk_score": round(float(r["risk_score"]), 2),
                "drawdown_pct": round(float(r["drawdown_pct"]), 2),
                "vol_20d": round(float(r["vol_20d"]) if pd.notna(r["vol_20d"]) else 0.0, 2),
            }
            for _, r in grp.iterrows()
        ]

    # Step 6: Synthetic Loan Book & Canonical Stress Tests
    t_stress_start = time.perf_counter()
    loan_book = generate_synthetic_loan_book(scorecard, risk_cfg=risk_cfg)
    scenarios = run_canonical_stress_tests(loan_book["accounts"], clean_df, risk_cfg=risk_cfg)
    stress_test_payload = {
        "book_summary": loan_book["book_summary"],
        "scenarios": scenarios,
        "loan_book_by_ticker": loan_book["loan_book_by_ticker"],
        "account_sample": loan_book["account_sample"],
    }
    t_stress_dur = round(time.perf_counter() - t_stress_start, 3)

    # Step 7: Walk-Forward Validation
    t_val_start = time.perf_counter()
    validation_payload = run_walkforward_validation(
        scored_df,
        clean_df,
        risk_cfg=risk_cfg,
        benchmark_col=benchmark_col,
    )
    t_val_dur = round(time.perf_counter() - t_val_start, 3)

    date_range = {
        "start": pd.Timestamp(clean_df.index.min()).strftime("%Y-%m-%d"),
        "end": as_of_str,
        "trading_days": int(len(clean_df)),
    }
    write_validation_report(
        validation_payload,
        output_path=validation_report_output,
        data_mode=data_mode,
        date_range=date_range,
    )

    # Step 8: Morning Briefs (latest 5 trading sessions)
    expected_session = last_completed_session_date(universe_cfg=universe_cfg)
    computed_is_stale = is_data_stale(as_of_str, universe_cfg=universe_cfg, last_completed=expected_session)
    exp_cfg = universe_cfg.get("expanded_universe", {})
    t_brief_start = time.perf_counter()
    briefs = build_morning_briefs(
        scored_df,
        clean_df,
        benchmark_col=benchmark_col,
        num_days=5,
        data_mode=data_mode,
        is_stale=computed_is_stale,
        use_llm=use_llm,
        alerts_cfg=alerts_cfg,
        risk_cfg=risk_cfg,
    )
    t_brief_dur = round(time.perf_counter() - t_brief_start, 3)

    if briefs:
        brief_out = Path(latest_brief_html_output)
        brief_out.parent.mkdir(parents=True, exist_ok=True)
        brief_out.write_text(briefs[0]["html"], encoding="utf-8")

    # Step 9: Honest Pipeline Health & DQ Quarantine telemetry (no audit artifact for legacy CSV -> bronze is unknown)
    build_run_id = resolve_build_run_id()
    brief_all_guarded = bool(briefs) and all(b["guarded_summary"]["guard_passed"] for b in briefs)
    brief_status = "SUCCESS" if brief_all_guarded else ("DEGRADED" if briefs else "FAILED")
    pipeline_payload = build_pipeline_telemetry(
        as_of_str=as_of_str,
        build_run_id=build_run_id,
        audit_path=None,
        total_obs=total_obs,
        quarantine_rows=len(dq_quarantine),
        quarantine_repaired=None,
        quarantine_sample=dq_quarantine[:25],
        measured_steps=[
            {
                "step": "silver_transform",
                "rows_in": total_obs,
                "rows_out": max(0, total_obs - len(dq_quarantine)),
                "rows_quarantined": len(dq_quarantine),
                "duration_s": t_silver_dur,
                "ok": total_obs > 0,
            },
            {
                "step": "gold_build",
                "rows_in": total_obs,
                "rows_out": int(len(scored_df)),
                "rows_quarantined": 0,
                "duration_s": t_gold_dur,
                "ok": len(scored_df) > 0 and len(scorecard) > 0,
            },
            {
                "step": "stress_and_validation",
                "rows_in": int(len(scored_df)),
                "rows_out": int(loan_book["book_summary"]["total_accounts"]),
                "rows_quarantined": 0,
                "duration_s": t_stress_dur + t_val_dur,
                "ok": len(scenarios) > 0 and bool(validation_payload.get("summary")),
            },
            {
                "step": "morning_brief",
                "rows_in": int(len(scorecard)),
                "rows_out": len(briefs),
                "rows_quarantined": 0,
                "duration_s": t_brief_dur,
                "status": brief_status,
            },
        ],
    )

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    bundle = {
        "meta": {
            "project_name": "VN Market Risk Platform",
            "as_of_date": as_of_str,
            "last_completed_session": expected_session.isoformat(),
            "market_timezone": str(exp_cfg.get("market_timezone", "Asia/Ho_Chi_Minh")),
            "market_close_cutoff": str(exp_cfg.get("market_close_cutoff", "15:30")),
            "generated_at": generated_at,
            "build_run_id": build_run_id,
            "universe_name": "HNX30 (HOSE/HNX Pipeline Ready)",
            "total_tickers": len(scorecard),
            "date_range": date_range,
            "data_mode": data_mode,
            "data_mode_note": (
                "Computed from real historical EOD adjusted close prices "
                f"(hnx30_daily_prices.csv, {date_range['start']} to {date_range['end']}). "
                "Liquidity (ADTV/Amihud) uses deterministic causal proxy estimates until live OHLCV ingestion backfill runs."
            ),
            "is_stale": computed_is_stale,
            "weights": {k: float(v) for k, v in risk_cfg["weights"].items()},
        },
        "market_overview": {
            "indices": indices,
            "breadth": breadth,
        },
        "sectors": sectors,
        "factor_heatmap": factor_heatmap,
        "scorecard": scorecard,
        "alerts": alerts,
        "price_series": price_series,
        "ticker_risk_history": ticker_risk_history,
        "stress_test": stress_test_payload,
        "validation": validation_payload,
        "survivorship_study": None,
        "briefs": briefs,
        "pipeline": pipeline_payload,
        "broker_margin_debt": load_broker_margin_summary(),
        "marginability": None,
    }

    out_file = Path(bundle_output)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    # NaN/Inf -> null: `JSON.parse` in the browser (and PostgREST) rejects bare NaN tokens.
    out_file.write_text(
        json.dumps(json_safe(bundle), ensure_ascii=False, separators=(",", ":"), allow_nan=False),
        encoding="utf-8",
    )

    total_elapsed = time.perf_counter() - t0
    size_mb = out_file.stat().st_size / (1024 * 1024)
    print(
        f"[OK] Built {out_file} ({size_mb:.2f} MB) in {total_elapsed:.2f}s | "
        f"as_of={as_of_str} | tickers={len(scorecard)} | alerts={len(alerts)} | "
        f"quarantined={len(dq_quarantine)}"
    )
    return bundle


def refresh_marginability_bundle(bundle_output: Path | str = DEFAULT_BUNDLE_PATH) -> Dict[str, Any]:
    """Rebuild marginability at the existing dashboard date without rewriting unrelated artifacts."""
    path = Path(bundle_output)
    bundle = json.loads(path.read_text(encoding="utf-8"))
    bundle["marginability"] = build_marginability_bundle_payload(as_of=bundle["meta"]["as_of_date"])
    _write_bundle(bundle, path)
    return bundle


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build dashboard bundle, validation report and morning brief.")
    parser.add_argument(
        "--marginability-only", action="store_true",
        help="Refresh marginability at the existing bundle as_of_date using local data and the trained model.",
    )
    parser.add_argument(
        "--use-llm",
        action="store_true",
        default=os.getenv("BRIEF_USE_LLM", "").strip().lower() in {"1", "true", "yes"},
        help="Request a Gemini summary (needs GEMINI_API_KEY); numeric guard falls back to template on any mismatch.",
    )
    parser.add_argument(
        "--merge-live",
        action="store_true",
        help="First append verified live EOD closes from --bronze-dir onto hnx30_daily_prices.csv "
        "(ingestion/merge_eod.py guardrails; CSV untouched unless a new date qualifies).",
    )
    parser.add_argument("--bronze-dir", default=str(PROJECT_ROOT / "data" / "bronze_ohlcv"))
    parser.add_argument(
        "--ohlcv",
        default=str(DEFAULT_OHLCV_PATH),
        help="Canonical HOSE + HNX OHLCV (ohlcv_live). Falls back to hnx30_daily_prices.csv when absent; "
        "pass '' to force the legacy eod_close_proxy build.",
    )
    parser.add_argument(
        "--allow-ca-rescale",
        action="store_true",
        help="With --merge-live: splice tickers whose overlap ratio is a constant corporate-action factor.",
    )
    cli_args = parser.parse_args()
    if cli_args.marginability_only:
        if cli_args.merge_live or cli_args.use_llm:
            parser.error("--marginability-only cannot be combined with --merge-live or --use-llm")
        refreshed = refresh_marginability_bundle()
        print(f"[OK] Refreshed marginability -> {DEFAULT_BUNDLE_PATH} | as_of={refreshed['meta']['as_of_date']}")
        raise SystemExit(0)
    if cli_args.merge_live:
        maybe_merge_live(
            PROJECT_ROOT / "hnx30_daily_prices.csv",
            cli_args.bronze_dir,
            allow_ca_rescale=cli_args.allow_ca_rescale,
        )
    build_dashboard_bundle(use_llm=cli_args.use_llm, ohlcv_path=cli_args.ohlcv or None)

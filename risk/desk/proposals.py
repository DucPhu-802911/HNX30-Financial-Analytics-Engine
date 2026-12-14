"""Full-universe tier snapshots, initial policy v1, and causal daily desk proposals (Phase 3 Task 2).

Design & invariants:
- Full HOSE/HNX listed common-stock universe as the join base (never dashboard top 50 or
  the 100-name dashboard scorecard universe).
- Zero look-ahead: prices, disclosures, financials, and official non-marginable lists are
  filtered strictly to records visible at ``as_of`` (reusing ``ineligible_at``'s
  ``announce_date <= as_of`` semantics and ``events_known_at``'s ``event_date <= as_of``).
- Official ineligibility is a hard rule at 0%: automatic ``remove`` with cited source URL
  and announce date, even when the model scorer omitted the ticker or tier data is absent.
- Missing model score stays ``None`` (never coerced to 0 and never authorizes restoration).
- Missing tier data in v1 clamps to 0% with an explicit ``missing_tier_coverage`` reason.
- Rule precedence: regulatory removal -> model removal -> min(tier ratio, model cap) ->
  restoration -> no change.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
import pandas as pd
import yaml

from ingestion.disclosures import DEFAULT_EVENTS_PATH, DEFAULT_FINANCIALS_PATH, events_known_at
from ingestion.full_market import (
    DEFAULT_DATA_DIR,
    DEFAULT_UNIVERSE_HISTORY_PATH,
    load_full_market,
    load_universe_history,
)
from ingestion.margin_lists.store import DEFAULT_LISTS_PATH, ineligible_at, load_lists
from risk.config import get_ticker_metadata_map, load_risk_config, load_universe_config
from risk.desk.contracts import (
    ALLOWED_EXCHANGES,
    PolicyItem,
    PolicySnapshot,
    ProposalAction,
    ProposalDraft,
    validate_probability,
    validate_ratio_pct,
    validate_ticker,
)
from risk.marginability import load_marginability_config
from risk.marginability.features import (
    _load_benchmark_ohlcv,
    _load_delisted_ohlcv,
    build_features,
)
from risk.marginability.labels import DEFAULT_DELISTED_PATH
from risk.marginability.score import _build_active_common_universe
from risk.metrics import DEFAULT_EXCHANGE_BENCHMARKS, INDEX_TICKERS, compute_point_in_time_metrics
from risk.scoring import compute_risk_scores, map_risk_tier

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DESK_WORKFLOW_CONFIG_PATH = REPO_ROOT / "config" / "desk_workflow.yml"

TIER_SNAPSHOT_COLUMNS: tuple[str, ...] = (
    "as_of",
    "exchange",
    "ticker",
    "risk_score",
    "adtv_20d_bn_vnd",
    "risk_tier",
    "suggested_margin_ratio",
    "tier_data_available",
    "data_mode",
    "vol_20d",
    "amihud_20d",
    "floor_streak",
    "floor_days_60d",
    "max_drawdown_250d",
    "beta_120d",
    "days_to_liquidate",
    "pct_nonzero_vol_20d",
    "days_since_last_trade",
    "close",
    "adj_close",
)


def _to_date(value: date | datetime | pd.Timestamp | str) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _is_finite_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(fval)


def _opt_float(value: Any, ndigits: int = 6) -> float | None:
    if not _is_finite_number(value):
        return None
    return round(float(value), ndigits)


def _opt_int(value: Any) -> int | None:
    if not _is_finite_number(value):
        return None
    return int(round(float(value)))


def _normalize_exchange(value: Any) -> str:
    raw = str(value or "").strip()
    upper = raw.upper()
    if upper == "UPCOM":
        return "UPCoM"
    if upper in ALLOWED_EXCHANGES:
        return upper
    raise ValueError(f"Unsupported exchange code: {value!r}")


def load_desk_workflow_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load and validate ``config/desk_workflow.yml``."""
    path = Path(config_path) if config_path is not None else DEFAULT_DESK_WORKFLOW_CONFIG_PATH
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping in desk workflow config: {path}")
    proposals_cfg = data.get("proposals")
    if not isinstance(proposals_cfg, Mapping):
        raise ValueError(f"Missing 'proposals' section in desk workflow config: {path}")
    required = ("remove_probability", "cut_probability", "cut_cap_ratio_pct", "restore_probability_below")
    missing = [k for k in required if k not in proposals_cfg]
    if missing:
        raise ValueError(f"Missing required proposal keys in {path}: {missing}")
    return data


def _extract_proposal_cfg(cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    sub = cfg.get("proposals")
    return sub if isinstance(sub, Mapping) else cfg


def _allowed_tier_ratios(risk_cfg: Mapping[str, Any]) -> set[Decimal]:
    tiers = risk_cfg.get("margin_tiers") or {}
    ratios = {validate_ratio_pct(t["margin_ratio"]) for t in tiers.values() if isinstance(t, Mapping) and "margin_ratio" in t}
    if not ratios:
        raise ValueError("risk_cfg['margin_tiers'] must define at least one margin_ratio")
    return ratios


def official_ineligibility_details_at(
    lists: pd.DataFrame | None,
    as_of: date,
    exchange: str | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Return point-in-time official non-marginable citations strictly with ``announce_date <= as_of``.

    Replays the exact ``full_list`` + subsequent ``addition``/``removal`` chronological semantics
    of ``ingestion.margin_lists.store.ineligible_at`` and cross-checks membership against it.
    """
    if lists is None or lists.empty:
        return {}

    as_of_d = _to_date(as_of)
    df = lists.copy()
    df["_orig_idx"] = range(len(df))
    parsed_dates = pd.to_datetime(df["announce_date"], errors="coerce")
    df = df.loc[parsed_dates.notna()].copy()
    if df.empty:
        return {}

    df["_ann_date"] = parsed_dates.loc[df.index].dt.date
    df = df.loc[df["_ann_date"] <= as_of_d].copy()
    if df.empty:
        return {}

    df["_exchange"] = df["exchange"].astype(str).str.strip().str.upper()
    df["_ticker"] = df["ticker"].astype(str).str.strip().str.upper()
    df["_list_type"] = df["list_type"].astype(str).str.strip().str.lower()

    if exchange is not None:
        target_ex = exchange.strip().upper()
        df = df.loc[df["_exchange"] == target_ex]
        if df.empty:
            return {}

    def _row_citation(row: pd.Series, ex_code: str, tk_code: str) -> dict[str, Any]:
        eff_raw = str(row.get("effective_date", "") or "").strip()
        return {
            "exchange": ex_code,
            "ticker": tk_code,
            "announce_date": row["_ann_date"].isoformat(),
            "effective_date": eff_raw[:10] if eff_raw else row["_ann_date"].isoformat(),
            "list_type": str(row["_list_type"]),
            "reason_code": str(row.get("reason_code", "") or "").strip(),
            "reason_text": str(row.get("reason_text", "") or "").strip(),
            "source_url": str(row.get("source_url", "") or "").strip(),
        }

    details: dict[tuple[str, str], dict[str, Any]] = {}
    for ex_raw, grp in df.groupby("_exchange", sort=False):
        ex_u = str(ex_raw)
        grp_sorted = grp.sort_values(["_ann_date", "_orig_idx"], kind="mergesort")
        full_rows = grp_sorted.loc[grp_sorted["_list_type"] == "full_list"]

        current: dict[str, dict[str, Any]] = {}
        if not full_rows.empty:
            latest_full_date = full_rows["_ann_date"].max()
            for _, row in full_rows.loc[full_rows["_ann_date"] == latest_full_date].iterrows():
                tk = str(row["_ticker"])
                if tk:
                    current[tk] = _row_citation(row, ex_u, tk)
            deltas = grp_sorted.loc[
                (grp_sorted["_list_type"].isin(("addition", "removal")))
                & (grp_sorted["_ann_date"] >= latest_full_date)
            ]
        else:
            deltas = grp_sorted.loc[grp_sorted["_list_type"].isin(("addition", "removal"))]

        for _, row in deltas.iterrows():
            tk = str(row["_ticker"])
            if not tk:
                continue
            if row["_list_type"] == "addition":
                current[tk] = _row_citation(row, ex_u, tk)
            elif row["_list_type"] == "removal":
                current.pop(tk, None)

        # Guarantee strict parity with ingestion.margin_lists.store.ineligible_at
        expected_set = ineligible_at(lists, as_of=as_of_d, exchange=ex_u)
        if set(current.keys()) != expected_set:
            raise AssertionError(
                f"Point-in-time ineligibility mismatch on {ex_u} at {as_of_d}: "
                f"{set(current.keys()) ^ expected_set}"
            )
        for tk, info in current.items():
            details[(ex_u, tk)] = info

    return details


def _official_list_coverage_at(lists: pd.DataFrame | None, as_of: date) -> set[str]:
    """Require a cited full-list baseline visible at as_of, not merely isolated deltas."""
    required = {"announce_date", "exchange", "list_type", "source_url", "ticker"}
    if lists is None or lists.empty or not required.issubset(lists.columns):
        return set()
    dates = pd.to_datetime(lists["announce_date"], errors="coerce").dt.date
    full = lists.loc[
        (dates <= as_of)
        & lists["list_type"].astype(str).str.strip().str.lower().eq("full_list")
    ].copy()
    full["exchange"] = full["exchange"].astype(str).str.strip().str.upper()
    full["_date"] = dates.loc[full.index]
    covered = set()
    for exchange, rows in full.groupby("exchange"):
        latest = rows.loc[rows["_date"] == rows["_date"].max()]
        cited = latest["source_url"].fillna("").astype(str).str.strip().ne("")
        named = latest["ticker"].fillna("").astype(str).str.strip().ne("")
        if (cited & named).all():
            covered.add(exchange)
    return covered


def _missing_official_list_reason(exchange: str) -> dict[str, Any]:
    return {
        "code": "missing_official_list_coverage",
        "exchange": exchange,
        "message": "No verified exchange full-list coverage as of policy date; positive allocation blocked.",
    }


def _detect_data_mode(
    ohlcv: pd.DataFrame | None,
    as_of: date,
    explicit_mode: str | None = None,
) -> str:
    """Detect actual market data mode strictly from OHLCV rows dated ``<= as_of``."""
    if explicit_mode is not None and str(explicit_mode).strip():
        return str(explicit_mode).strip()
    if ohlcv is None or ohlcv.empty:
        return "eod_close_proxy"

    df = ohlcv.copy()
    dates = pd.to_datetime(df["date"], errors="coerce")
    df = df.loc[dates.notna() & (dates.dt.date <= as_of)]
    if df.empty:
        return "eod_close_proxy"

    if "ticker" in df.columns:
        tks = df["ticker"].astype(str).str.strip().str.upper()
        df = df.loc[~tks.isin(set(INDEX_TICKERS))]
    if df.empty:
        return "eod_close_proxy"

    has_val = "value_vnd" in df.columns and pd.to_numeric(df["value_vnd"], errors="coerce").dropna().gt(0).any()
    has_vol = "volume" in df.columns and pd.to_numeric(df["volume"], errors="coerce").dropna().gt(0).any()
    if has_val or has_vol:
        return "full_market_live"
    return "eod_close_proxy"


def _build_proxy_features(
    active_universe: pd.DataFrame,
    *,
    as_of: date,
    lookback_days: int,
    ohlcv: pd.DataFrame | None,
    delisted_ohlcv: pd.DataFrame | None,
    benchmark_ohlcv: pd.DataFrame | None,
    risk_cfg: dict[str, Any],
    universe_cfg: dict[str, Any],
) -> pd.DataFrame:
    """Strictly causal close-only fallback when volume/value_vnd are absent (``eod_close_proxy``)."""
    frames = [f for f in (ohlcv, delisted_ohlcv, benchmark_ohlcv) if f is not None and not f.empty]
    if not frames:
        return pd.DataFrame(columns=["as_of", "exchange", "ticker"])
    combined = pd.concat(frames, ignore_index=True)
    combined["date"] = pd.to_datetime(combined["date"], errors="coerce").dt.normalize()
    combined["ticker"] = combined["ticker"].astype(str).str.strip().str.upper()
    win_start_ts = pd.Timestamp(as_of - timedelta(days=lookback_days))
    as_of_ts = pd.Timestamp(as_of)
    combined = combined.loc[(combined["date"] >= win_start_ts) & (combined["date"] <= as_of_ts)].copy()
    if combined.empty:
        return pd.DataFrame(columns=["as_of", "exchange", "ticker"])

    price_col = "adj_close" if "adj_close" in combined.columns and combined["adj_close"].notna().any() else "close"
    combined[price_col] = pd.to_numeric(combined[price_col], errors="coerce")
    active_tickers = set(active_universe["ticker"].tolist())
    keep_tickers = active_tickers | set(INDEX_TICKERS)
    combined = combined.loc[combined["ticker"].isin(keep_tickers)].dropna(subset=[price_col])
    if combined.empty:
        return pd.DataFrame(columns=["as_of", "exchange", "ticker"])

    wide = combined.pivot_table(index="date", columns="ticker", values=price_col, aggfunc="last").sort_index()
    stock_cols = [c for c in wide.columns if c in active_tickers]
    if not stock_cols:
        return pd.DataFrame(columns=["as_of", "exchange", "ticker"])

    ex_map = dict(zip(active_universe["ticker"], active_universe["exchange"]))
    metadata = get_ticker_metadata_map(universe_cfg)
    # The final metadata group overrides dashboard membership with the as-of universe.
    proxy_universe_cfg = dict(universe_cfg)
    proxy_universe_cfg["hnx30"] = [
        {**metadata.get(tk, {}), "ticker": tk, "exchange": ex_map[tk]}
        for tk in stock_cols
    ]
    benchmarks = dict(
        (universe_cfg.get("expanded_universe", {}) or {}).get("exchange_benchmarks") or DEFAULT_EXCHANGE_BENCHMARKS
    )
    metric_parts = []
    for tk in stock_cols:
        bench_col = benchmarks[ex_map[tk]]
        use_cols = [tk] + ([bench_col] if bench_col in wide.columns else [])
        # Shared-calendar gaps must not manufacture returns, liquidity, or coverage.
        observed = wide[use_cols].dropna(subset=[tk])
        metrics, _ = compute_point_in_time_metrics(
            observed,
            risk_cfg=risk_cfg,
            universe_cfg=proxy_universe_cfg,
            benchmark_col=bench_col,
        )
        if bench_col not in wide.columns:
            metrics["beta_120d"] = np.nan
        metric_parts.append(metrics)
    metrics_df = pd.concat(metric_parts, ignore_index=True)
    if metrics_df.empty:
        return pd.DataFrame(columns=["as_of", "exchange", "ticker"])

    metrics_df = metrics_df.loc[metrics_df["ticker"].isin(active_tickers)].copy()
    metrics_df["exchange"] = metrics_df["ticker"].map(ex_map)
    metrics_df = metrics_df.sort_values(["ticker", "date"], kind="mergesort")
    snap = metrics_df.groupby("ticker", sort=False).tail(1).copy().reset_index(drop=True)
    snap["days_since_last_trade"] = [(as_of - pd.Timestamp(d).date()).days for d in snap["date"]]
    snap["pct_nonzero_vol_20d"] = np.nan
    snap["adj_close"] = snap["close"]
    snap["date"] = as_of_ts

    scored_parts = [
        compute_risk_scores(ex_snap.copy(), risk_cfg=risk_cfg)
        for _, ex_snap in snap.groupby("exchange", sort=True)
    ]
    scored = pd.concat(scored_parts, ignore_index=True) if scored_parts else compute_risk_scores(snap, risk_cfg=risk_cfg)
    scored["as_of"] = as_of
    return scored


def build_tier_snapshot(
    as_of: date,
    *,
    inputs: dict[str, Any],
    risk_cfg: dict,
) -> pd.DataFrame:
    """Compute a full-universe HOSE/HNX common-stock tier snapshot strictly at ``as_of``.

    Reuses Phase 1 full-market loaders, ``risk.marginability.features.build_features``, and
    ``risk.scoring.map_risk_tier``. Never reads dashboard top-50 scores or the 100-name
    dashboard scorecard universe. Active common stocks lacking price history remain in the
    returned frame with ``tier_data_available=False`` and ``suggested_margin_ratio=NaN``.
    """
    as_of_d = _to_date(as_of)
    inp = dict(inputs or {})
    r_cfg = dict(risk_cfg) if risk_cfg is not None else load_risk_config()
    u_cfg = dict(inp["universe_cfg"]) if inp.get("universe_cfg") is not None else load_universe_config()
    m_cfg = dict(inp["marginability_cfg"]) if inp.get("marginability_cfg") is not None else load_marginability_config()

    lookback_days = int((m_cfg.get("features") or {}).get("price_lookback_days", 420))
    load_start = as_of_d - timedelta(days=lookback_days)
    injected_ohlcv = "ohlcv" in inp and inp["ohlcv"] is not None

    ohlcv = inp["ohlcv"] if injected_ohlcv else load_full_market(load_start, as_of_d, data_dir=DEFAULT_DATA_DIR)
    lists = inp["lists"] if ("lists" in inp and inp["lists"] is not None) else load_lists(DEFAULT_LISTS_PATH)
    universe_history = (
        inp["universe_history"]
        if ("universe_history" in inp and inp["universe_history"] is not None)
        else load_universe_history(DEFAULT_UNIVERSE_HISTORY_PATH)
    )

    if "delisted_ohlcv" in inp and inp["delisted_ohlcv"] is not None:
        delisted_ohlcv = inp["delisted_ohlcv"]
    elif injected_ohlcv:
        delisted_ohlcv = pd.DataFrame()
    else:
        delisted_ohlcv = _load_delisted_ohlcv(load_start, as_of_d, path=DEFAULT_DELISTED_PATH)

    if "benchmark_ohlcv" in inp and inp["benchmark_ohlcv"] is not None:
        benchmark_ohlcv = inp["benchmark_ohlcv"]
    elif injected_ohlcv:
        benchmark_ohlcv = pd.DataFrame()
    else:
        benchmark_ohlcv = _load_benchmark_ohlcv(load_start, as_of_d)

    if "events" in inp and inp["events"] is not None:
        events = inp["events"]
    elif injected_ohlcv:
        events = pd.DataFrame()
    else:
        events = pd.read_csv(DEFAULT_EVENTS_PATH, dtype=str).fillna("") if DEFAULT_EVENTS_PATH.exists() else pd.DataFrame()

    if "financials" in inp and inp["financials"] is not None:
        financials = inp["financials"]
    elif injected_ohlcv:
        financials = pd.DataFrame()
    else:
        financials = pd.read_csv(DEFAULT_FINANCIALS_PATH) if DEFAULT_FINANCIALS_PATH.exists() else pd.DataFrame()

    data_mode = _detect_data_mode(ohlcv, as_of_d, explicit_mode=inp.get("data_mode"))

    active_universe, _ = _build_active_common_universe(as_of_d, lists, universe_history, delisted_ohlcv, m_cfg)
    if active_universe.empty:
        return pd.DataFrame(columns=list(TIER_SNAPSHOT_COLUMNS))

    if data_mode == "eod_close_proxy":
        feats = _build_proxy_features(
            active_universe,
            as_of=as_of_d,
            lookback_days=lookback_days,
            ohlcv=ohlcv,
            delisted_ohlcv=delisted_ohlcv,
            benchmark_ohlcv=benchmark_ohlcv,
            risk_cfg=r_cfg,
            universe_cfg=u_cfg,
        )
    else:
        feats = build_features(
            active_universe,
            ohlcv=ohlcv,
            delisted_ohlcv=delisted_ohlcv,
            benchmark_ohlcv=benchmark_ohlcv,
            events=events,
            financials=financials,
            lists=lists,
            universe_history=universe_history,
            cfg=m_cfg,
            risk_cfg=r_cfg,
            universe_cfg=u_cfg,
        )

    feature_merge_cols = [
        "as_of",
        "exchange",
        "ticker",
        "risk_score",
        "adtv_20d_bn_vnd",
        "vol_20d",
        "amihud_20d",
        "floor_streak",
        "floor_days_60d",
        "max_drawdown_250d",
        "beta_120d",
        "days_to_liquidate",
        "pct_nonzero_vol_20d",
        "days_since_last_trade",
        "close",
        "adj_close",
    ]
    if feats is not None and not feats.empty:
        available_cols = [c for c in feature_merge_cols if c in feats.columns]
        merged = active_universe.merge(
            feats[available_cols],
            on=["as_of", "exchange", "ticker"],
            how="left",
        )
    else:
        merged = active_universe.copy()
        for col in feature_merge_cols[3:]:
            merged[col] = np.nan

    for col in feature_merge_cols[3:]:
        if col not in merged.columns:
            merged[col] = np.nan

    tiers_out: list[str | None] = []
    ratios_out: list[float] = []
    avail_out: list[bool] = []
    for score_val, adtv_val in zip(merged["risk_score"], merged["adtv_20d_bn_vnd"]):
        if _is_finite_number(score_val) and _is_finite_number(adtv_val):
            t_code, m_ratio = map_risk_tier(float(score_val), float(adtv_val), r_cfg)
            tiers_out.append(t_code)
            ratios_out.append(float(m_ratio))
            avail_out.append(True)
        else:
            tiers_out.append(None)
            ratios_out.append(float("nan"))
            avail_out.append(False)

    merged["risk_tier"] = tiers_out
    merged["suggested_margin_ratio"] = ratios_out
    merged["tier_data_available"] = avail_out
    merged["data_mode"] = data_mode

    merged = (
        merged[list(TIER_SNAPSHOT_COLUMNS)]
        .sort_values(["exchange", "ticker"], kind="mergesort")
        .reset_index(drop=True)
    )
    return merged


def _resolve_tier_ratio_from_row(row: Mapping[str, Any], risk_cfg: Mapping[str, Any]) -> tuple[Decimal | None, str | None]:
    """Extract ``(suggested_ratio_pct, risk_tier)`` from a tier snapshot row, or ``(None, None)`` if missing."""
    if "tier_data_available" in row and row["tier_data_available"] is not None:
        if not bool(row["tier_data_available"]):
            return None, None

    tier_raw = row.get("risk_tier")
    tier_str = str(tier_raw).strip().upper() if (tier_raw is not None and not pd.isna(tier_raw) and str(tier_raw).strip()) else None

    ratio_raw = row.get("suggested_margin_ratio")
    if _is_finite_number(ratio_raw):
        ratio_dec = validate_ratio_pct(int(round(float(ratio_raw))))
        return ratio_dec, tier_str

    score_raw = row.get("risk_score")
    adtv_raw = row.get("adtv_20d_bn_vnd")
    if _is_finite_number(score_raw) and _is_finite_number(adtv_raw):
        t_code, m_ratio = map_risk_tier(float(score_raw), float(adtv_raw), dict(risk_cfg))
        return validate_ratio_pct(m_ratio), t_code

    return None, None


def _make_regulatory_reason(reg_info: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "code": "regulatory",
        "category": "regulatory",
        "exchange": reg_info["exchange"],
        "list_type": reg_info["list_type"],
        "announce_date": reg_info["announce_date"],
        "effective_date": reg_info["effective_date"],
        "reason_code": reg_info["reason_code"],
        "reason_text": reg_info["reason_text"],
        "source_url": reg_info["source_url"],
        "message": (
            f"Officially non-marginable on {reg_info['exchange']} "
            f"({reg_info['list_type']}, announced {reg_info['announce_date']})."
        ),
    }


def build_initial_policy(
    as_of: date,
    tiers: pd.DataFrame,
    lists: pd.DataFrame,
    *,
    workspace_id: UUID | None = None,
    policy_id: UUID | None = None,
    risk_cfg: Mapping[str, Any] | None = None,
) -> list[PolicyItem]:
    """Build Policy v1 items from tier-rule ratios with official exclusions clamped to 0%.

    Missing tier data or verified exchange full-list coverage yields 0% with a coverage reason.
    """
    as_of_d = _to_date(as_of)
    r_cfg = dict(risk_cfg) if risk_cfg is not None else load_risk_config()
    allowed_ratios = _allowed_tier_ratios(r_cfg)

    if tiers is None or tiers.empty:
        return []

    inelig_map = official_ineligibility_details_at(lists, as_of=as_of_d)
    covered_exchanges = _official_list_coverage_at(lists, as_of_d)

    seen: dict[str, tuple[str, dict[str, Any]]] = {}
    for _, row in tiers.iterrows():
        tk = validate_ticker(str(row["ticker"]))
        ex = _normalize_exchange(row["exchange"])
        seen[tk] = (ex, row.to_dict())

    items: list[PolicyItem] = []
    for tk, (ex, row_dict) in sorted(seen.items(), key=lambda kv: (kv[1][0], kv[0])):
        reg_info = inelig_map.get((ex.upper(), tk))
        tier_ratio, risk_tier = _resolve_tier_ratio_from_row(row_dict, r_cfg)

        reasons: list[dict[str, Any]] = []
        if reg_info is not None:
            ratio_pct = Decimal("0")
            reasons.append(_make_regulatory_reason(reg_info))
            if tier_ratio is None:
                reasons.append(
                    {
                        "code": "missing_tier_coverage",
                        "message": "Missing market/tier data as of policy date.",
                    }
                )
        elif tier_ratio is None:
            ratio_pct = Decimal("0")
            reasons.append(
                {
                    "code": "missing_tier_coverage",
                    "message": "Missing market/tier data as of policy date; clamped to 0%.",
                }
            )
        else:
            if tier_ratio not in allowed_ratios:
                raise ValueError(f"Tier ratio {tier_ratio} for {tk} not in configured ratios {sorted(allowed_ratios)}")
            ratio_pct = tier_ratio
            reasons.append(
                {
                    "code": "tier_rule",
                    "risk_tier": risk_tier,
                    "suggested_margin_ratio": int(tier_ratio),
                }
            )

        if reg_info is None and ex.upper() not in covered_exchanges:
            ratio_pct = Decimal("0")
            reasons.append(_missing_official_list_reason(ex))

        items.append(
            PolicyItem(
                workspace_id=workspace_id,
                policy_id=policy_id,
                exchange=ex,  # type: ignore[arg-type]
                ticker=tk,
                ratio_pct=ratio_pct,
                reasons=reasons,
            )
        )

    return items


def _canonical_evidence_hash(
    *,
    ticker: str,
    exchange: str,
    base_policy_id: UUID,
    action: ProposalAction,
    current_ratio_pct: Decimal,
    proposed_ratio_pct: Decimal,
    p_ineligible_next: Decimal | None,
    reasons: list[dict[str, Any]],
) -> str:
    payload = {
        "ticker": ticker,
        "exchange": exchange,
        "base_policy_id": str(base_policy_id),
        "action": action.value,
        "current_ratio_pct": f"{current_ratio_pct:.2f}",
        "proposed_ratio_pct": f"{proposed_ratio_pct:.2f}",
        "p_ineligible_next": None if p_ineligible_next is None else f"{p_ineligible_next:.8f}",
        "reasons": reasons,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_model_top_reasons(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        feat = str(item.get("feature", "") or "").strip()
        contrib = _opt_float(item.get("contribution"), ndigits=6)
        if feat and contrib is not None:
            out.append({"feature": feat, "contribution": contrib})
    return out


def _build_risk_factor_reason(row: Mapping[str, Any] | None, risk_tier: str | None) -> dict[str, Any] | None:
    if not row:
        return None
    metrics: dict[str, Any] = {}
    for col, ndigits in (
        ("vol_20d", 4),
        ("adtv_20d_bn_vnd", 4),
        ("amihud_20d", 6),
        ("max_drawdown_250d", 4),
        ("beta_120d", 4),
        ("days_to_liquidate", 4),
        ("pct_nonzero_vol_20d", 4),
    ):
        val = _opt_float(row.get(col), ndigits=ndigits)
        if val is not None:
            metrics[col] = val
    for col in ("floor_streak", "floor_days_60d", "days_since_last_trade"):
        ival = _opt_int(row.get(col))
        if ival is not None:
            metrics[col] = ival
    risk_score = _opt_float(row.get("risk_score"), ndigits=4)
    if risk_score is None and risk_tier is None and not metrics:
        return None
    return {
        "code": "risk_factors",
        "risk_tier": risk_tier,
        "risk_score": risk_score,
        "metrics": metrics,
    }


def _index_causal_disclosures(
    disclosures: pd.DataFrame | None,
    as_of: date,
    *,
    lookback_days: int,
    max_per_ticker: int,
) -> dict[str, list[dict[str, Any]]]:
    if disclosures is None or disclosures.empty or max_per_ticker <= 0:
        return {}
    known = events_known_at(disclosures, as_of=as_of, lookback_days=lookback_days)
    if known.empty:
        return {}
    sub = known.copy()
    sub["_tk"] = sub["ticker"].astype(str).str.strip().str.upper()
    sub["_dt"] = pd.to_datetime(sub["event_date"], errors="coerce").dt.strftime("%Y-%m-%d")
    sub["_et"] = sub["event_type"].astype(str).str.strip().str.lower()
    sub["_url"] = sub["source_url"].fillna("").astype(str).str.strip() if "source_url" in sub.columns else ""
    sub["_detail"] = sub["detail"].fillna("").astype(str).str.strip() if "detail" in sub.columns else ""
    sub = sub.loc[(sub["_tk"] != "") & sub["_dt"].notna()].copy()
    if sub.empty:
        return {}

    sub = sub.sort_values(["_tk", "_dt", "_et", "_url", "_detail"], ascending=[True, False, True, True, True], kind="mergesort")
    indexed: dict[str, list[dict[str, Any]]] = {}
    for tk, grp in sub.groupby("_tk", sort=False):
        entries: list[dict[str, Any]] = []
        for _, r in grp.head(max_per_ticker).iterrows():
            entries.append(
                {
                    "code": "disclosure",
                    "event_date": str(r["_dt"]),
                    "event_type": str(r["_et"]),
                    "detail": str(r["_detail"]),
                    "source_url": str(r["_url"]),
                }
            )
        indexed[str(tk)] = entries
    return indexed


def build_proposals(
    as_of: date,
    tiers: pd.DataFrame,
    scores: pd.DataFrame,
    lists: pd.DataFrame,
    disclosures: pd.DataFrame,
    policy: PolicySnapshot,
    cfg: dict,
    *,
    risk_cfg: Mapping[str, Any] | None = None,
) -> list[ProposalDraft]:
    """Build deterministic, zero-look-ahead daily ticker proposals against ``policy``.

    Rule precedence:
      1. Regulatory removal (official exchange list at ``announce_date <= as_of``) -> 0%.
      2. Model removal (``p_ineligible_next >= remove_probability``) -> 0%.
      3. Downward cap/cut via ``min(tier_ratio, model_cap)`` (where ``model_cap = cut_cap_ratio_pct``
         when ``p_ineligible_next >= cut_probability``); positive becoming 0% is ``remove``,
         positive-to-lower-positive is ``cut_ratio``, positive-to-higher-positive is ``no_change``.
      4. Restoration (verified official list coverage, eligible, ``current == 0%``, non-null ``p < restore_probability_below``,
         and positive ``tier_ratio`` available) -> ``tier_ratio``.
      5. No change.
    """
    as_of_d = _to_date(as_of)
    r_cfg = dict(risk_cfg) if risk_cfg is not None else load_risk_config()
    allowed_ratios = _allowed_tier_ratios(r_cfg)

    p_cfg = _extract_proposal_cfg(cfg)
    remove_prob = validate_probability(p_cfg["remove_probability"])
    cut_prob = validate_probability(p_cfg["cut_probability"])
    cut_cap_ratio = validate_ratio_pct(p_cfg["cut_cap_ratio_pct"])
    restore_prob_below = validate_probability(p_cfg["restore_probability_below"])
    assert remove_prob is not None and cut_prob is not None and restore_prob_below is not None
    if cut_cap_ratio not in allowed_ratios:
        raise ValueError(f"cut_cap_ratio_pct {cut_cap_ratio} not in risk tier ratios {sorted(allowed_ratios)}")

    disc_lookback = int(p_cfg.get("disclosure_lookback_days", 90))
    max_disc = int(p_cfg.get("max_disclosures_per_ticker", 5))
    model_semantics = str(p_cfg.get("model_semantics", "p_ineligible_next_official_list"))

    # Index current approved policy items by ticker
    policy_by_ticker: dict[str, PolicyItem] = {item.ticker: item for item in policy.items}

    # Index tiers by ticker (full active common-stock universe)
    tiers_by_ticker: dict[str, tuple[str, dict[str, Any]]] = {}
    if tiers is not None and not tiers.empty:
        for _, row in tiers.iterrows():
            tk = validate_ticker(str(row["ticker"]))
            ex = _normalize_exchange(row["exchange"])
            tiers_by_ticker[tk] = (ex, row.to_dict())

    # Join base: full active common-stock universe union currently approved policy tickers
    universe_map: dict[str, str] = {tk: ex for tk, (ex, _) in tiers_by_ticker.items()}
    for tk, p_item in policy_by_ticker.items():
        universe_map.setdefault(tk, p_item.exchange)

    # Index scores by (exchange, ticker) and ticker fallback; missing/NaN stays None (NEVER 0)
    scores_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    scores_by_ticker: dict[str, dict[str, Any]] = {}
    if scores is not None and not scores.empty:
        for _, row in scores.iterrows():
            tk = validate_ticker(str(row["ticker"]))
            ex_raw = row.get("exchange")
            ex = _normalize_exchange(ex_raw) if (ex_raw is not None and str(ex_raw).strip()) else ""
            raw_p = row.get("p_ineligible_next")
            p_dec = validate_probability(raw_p) if _is_finite_number(raw_p) else None
            entry = {
                "p_ineligible_next": p_dec,
                "top_reasons": _normalize_model_top_reasons(row.get("top_reasons")),
            }
            if ex:
                scores_by_key[(ex.upper(), tk)] = entry
            scores_by_ticker[tk] = entry

    inelig_map = official_ineligibility_details_at(lists, as_of=as_of_d)
    covered_exchanges = _official_list_coverage_at(lists, as_of_d)
    disc_by_ticker = _index_causal_disclosures(
        disclosures,
        as_of=as_of_d,
        lookback_days=disc_lookback,
        max_per_ticker=max_disc,
    )

    drafts: list[ProposalDraft] = []
    for tk, ex in sorted(universe_map.items(), key=lambda kv: (kv[1], kv[0])):
        p_item = policy_by_ticker.get(tk)
        curr_ratio = p_item.ratio_pct if p_item is not None else Decimal("0")

        tier_entry = tiers_by_ticker.get(tk)
        tier_row = tier_entry[1] if tier_entry is not None else None
        tier_ratio, risk_tier = _resolve_tier_ratio_from_row(tier_row, r_cfg) if tier_row is not None else (None, None)

        score_entry = scores_by_key.get((ex.upper(), tk)) or scores_by_ticker.get(tk)
        p_val: Decimal | None = score_entry["p_ineligible_next"] if score_entry is not None else None
        top_reasons: list[dict[str, Any]] = score_entry["top_reasons"] if score_entry is not None else []

        reg_info = inelig_map.get((ex.upper(), tk))
        has_model_score = p_val is not None
        has_tier_data = tier_ratio is not None
        has_official_list = ex.upper() in covered_exchanges

        reasons: list[dict[str, Any]] = []
        action: ProposalAction
        proposed_ratio: Decimal

        # Precedence 1: Official regulatory exclusion (hard 0% rule; survives missing model/tier data)
        if reg_info is not None:
            proposed_ratio = Decimal("0")
            action = ProposalAction.REMOVE if curr_ratio > Decimal("0") else ProposalAction.NO_CHANGE
            reasons.append(_make_regulatory_reason(reg_info))

        # Precedence 2: Model removal threshold (p >= remove_probability -> 0%)
        elif p_val is not None and p_val >= remove_prob:
            proposed_ratio = Decimal("0")
            action = ProposalAction.REMOVE if curr_ratio > Decimal("0") else ProposalAction.NO_CHANGE
            reasons.append(
                {
                    "code": "model_remove",
                    "p_ineligible_next": str(p_val),
                    "threshold": str(remove_prob),
                    "model_semantics": model_semantics,
                    "message": f"Model ineligibility probability {p_val} >= {remove_prob}; remove from marginable list.",
                }
            )

        # Precedence 3: Active positive ratio -> evaluate min(tier_ratio, model_cap) downward only
        elif curr_ratio > Decimal("0"):
            model_cap: Decimal | None = cut_cap_ratio if (p_val is not None and p_val >= cut_prob) else None
            ceilings = [c for c in (tier_ratio, model_cap) if c is not None]
            if ceilings:
                target_ratio = min(ceilings)
                if target_ratio < curr_ratio:
                    proposed_ratio = target_ratio
                    action = ProposalAction.REMOVE if proposed_ratio == Decimal("0") else ProposalAction.CUT_RATIO
                    if model_cap is not None and model_cap < curr_ratio:
                        reasons.append(
                            {
                                "code": "model_cut_cap",
                                "p_ineligible_next": str(p_val),
                                "threshold": str(cut_prob),
                                "cut_cap_ratio_pct": int(cut_cap_ratio),
                                "model_semantics": model_semantics,
                                "message": f"Model probability {p_val} >= {cut_prob}; cap margin ratio at {int(cut_cap_ratio)}%.",
                            }
                        )
                    if tier_ratio is not None and tier_ratio < curr_ratio:
                        reasons.append(
                            {
                                "code": "tier_remove" if tier_ratio == Decimal("0") else "tier_cut",
                                "risk_tier": risk_tier,
                                "suggested_margin_ratio": int(tier_ratio),
                                "message": f"Tier {risk_tier or 'E'} suggests {int(tier_ratio)}% (below current {int(curr_ratio)}%).",
                            }
                        )
                else:
                    # Positive-to-higher-positive (or equal) is no_change in this phase
                    proposed_ratio = curr_ratio
                    action = ProposalAction.NO_CHANGE
            else:
                # Missing both tier data and model cap: never increase risk, hold current ratio with coverage note
                proposed_ratio = curr_ratio
                action = ProposalAction.NO_CHANGE
                reasons.append(
                    {
                        "code": "missing_tier_coverage",
                        "message": "Tier data unavailable; holding current approved ratio without risk increase.",
                    }
                )

        # Precedence 4: Restoration from 0% (eligible, non-null p < restore_probability_below, positive tier_ratio)
        else:
            if (has_official_list and has_model_score and p_val < restore_prob_below
                    and has_tier_data and tier_ratio > Decimal("0")):
                model_cap = cut_cap_ratio if p_val >= cut_prob else None
                proposed_ratio = min(tier_ratio, model_cap) if model_cap is not None else tier_ratio
                if proposed_ratio > Decimal("0"):
                    action = ProposalAction.RESTORE
                    reasons.append(
                        {
                            "code": "restore",
                            "p_ineligible_next": str(p_val),
                            "threshold": str(restore_prob_below),
                            "risk_tier": risk_tier,
                            "suggested_margin_ratio": int(proposed_ratio),
                            "model_semantics": model_semantics,
                            "message": f"Eligible ticker with p={p_val} < {restore_prob_below} and Tier {risk_tier}; restore to {int(proposed_ratio)}%.",
                        }
                    )
                else:
                    action = ProposalAction.NO_CHANGE
                    proposed_ratio = Decimal("0")
            else:
                action = ProposalAction.NO_CHANGE
                proposed_ratio = Decimal("0")
                if not has_official_list:
                    reasons.append(_missing_official_list_reason(ex))
                if not has_model_score:
                    reasons.append(
                        {
                            "code": "missing_model_score",
                            "message": "Model score unavailable; restoration blocked.",
                        }
                    )
                if not has_tier_data:
                    reasons.append(
                        {
                            "code": "missing_tier_coverage",
                            "message": "Tier data unavailable; restoration blocked.",
                        }
                    )

        # Record any missing evidence dimensions explicitly even when a downward cut/remove fired,
        # and always emit an explicit evidence_coverage summary so DB guards can fail closed.
        existing_codes = {r.get("code") for r in reasons}
        if reg_info is None and not has_official_list and "missing_official_list_coverage" not in existing_codes:
            reasons.append(_missing_official_list_reason(ex))
        if reg_info is None and not has_model_score and "missing_model_score" not in existing_codes:
            reasons.append(
                {
                    "code": "missing_model_score",
                    "message": "Model score unavailable; risk increase blocked.",
                }
            )
        if not has_tier_data and "missing_tier_coverage" not in existing_codes:
            reasons.append(
                {
                    "code": "missing_tier_coverage",
                    "message": "Tier data unavailable; risk increase blocked.",
                }
            )
        reasons.append(
            {
                "code": "evidence_coverage",
                "model_score": has_model_score,
                "tier_data": has_tier_data,
                "official_list": has_official_list,
                "complete": has_model_score and has_tier_data and has_official_list,
            }
        )

        # Attach model factor contributions & semantics when model score is present
        if p_val is not None or top_reasons:
            reasons.append(
                {
                    "code": "model_factors",
                    "model_semantics": model_semantics,
                    "p_ineligible_next": None if p_val is None else str(p_val),
                    "top_reasons": top_reasons,
                }
            )

        # Attach market risk factor breakdown when tier metrics are present
        rf_reason = _build_risk_factor_reason(tier_row, risk_tier)
        if rf_reason is not None:
            reasons.append(rf_reason)

        # Attach strictly causal disclosures (event_date <= as_of)
        for disc_entry in disc_by_ticker.get(tk, ()):
            reasons.append(disc_entry)

        ev_hash = _canonical_evidence_hash(
            ticker=tk,
            exchange=ex,
            base_policy_id=policy.version.id,
            action=action,
            current_ratio_pct=curr_ratio,
            proposed_ratio_pct=proposed_ratio,
            p_ineligible_next=p_val,
            reasons=reasons,
        )

        drafts.append(
            ProposalDraft(
                ticker=tk,
                exchange=ex,  # type: ignore[arg-type]
                as_of=as_of_d,
                base_policy_id=policy.version.id,
                action=action,
                current_ratio_pct=curr_ratio,
                proposed_ratio_pct=proposed_ratio,
                p_ineligible_next=p_val,
                reasons=reasons,
                evidence_hash=ev_hash,
            )
        )

    return drafts

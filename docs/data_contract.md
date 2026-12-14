# Shared Data Contract: `web/public/data/dashboard_bundle.json`

Both `scripts/build_dashboard_data.py` (producer) and `web/src/types/market.ts` (consumer) MUST adhere strictly to this JSON schema.

## Data modes

| `meta.data_mode` | Source | Universe |
|---|---|---|
| `ohlcv_live` (default) | `data/vn_market_ohlcv.csv.gz`: real HOSE + HNX OHLCV, `adj_close`, order-matched `volume` / `value_vnd` | `VN100 (HOSE + HNX)`: 100 equities (70 HOSE + 30 HNX) + `VNINDEX`, `VN30`, `HNXINDEX` |
| `eod_close_proxy` (fallback when the OHLCV file is absent) | `hnx30_daily_prices.csv` (adjusted closes only) | HNX30; ADTV / Amihud are causal tier-based proxies; `ohlcv_recent` is omitted |

The `ohlcv_live` changes only **add** fields. Every field documented for `eod_close_proxy` is still present with the same type.

### `ohlcv_live` field semantics

- **Returns, `vol_20d`, `vol_60d`, `max_drawdown_250d`, `drawdown_pct`, `high_52w_pct`** use split/dividend-adjusted `adj_close`. A session whose adjusted move exceeds `return_outlier_abs` (15.5%, impossible under any VN price band) is excluded from returns.
- **`beta_120d`** is exchange-matched: HOSE stocks are regressed on `VNINDEX` and HNX stocks on `HNXINDEX`.
- **`adtv_20d_bn_vnd`** is the 20D mean of real traded value (`value_vnd / 1e9`). **`amihud_20d`** is the 20D mean of `|r_adj| / max(value_bn, 0.01)`.
- **`vol_ratio_20d`** is today's volume divided by the mean volume of the previous 20 sessions (so today is not part of the baseline). It drives the `VOLUME_SPIKE` alerts and brief signals (`>= 3.0`).
- **`high_52w_pct`** is the % distance of today's adjusted level from its trailing-250-session high (`<= 0`). `is_52w_high` / `is_52w_low` are true when today's level breaks the prior 249-session high or low. They drive the `52W_HIGH` / `52W_LOW` brief signals.
- **`is_floor_close` / `is_ceiling_close` / `floor_streak`** use the RAW traded close against each stock's exchange band: HOSE ±7% gives a floor at ≤ −6.5% and a ceiling at ≥ +6.5%; HNX ±10% gives ≤ −9.5% / ≥ +9.5%. A raw move beyond the band is never counted as a floor or ceiling. On an ex-rights day the adjusted move is band-tested instead; an exchange transfer (UPCoM/HNX → HOSE) is flagged `venue_band_or_transfer`.
- **`exchange`** is the current listing venue (`HOSE` | `HNX`). **`index_group`** is one of `VN30` | `HOSE_MID` | `HNX30`.

```json
{
  "meta": {
    "project_name": "VN Market Risk Platform",
    "as_of_date": "2026-12-04",
    "generated_at": "2026-12-05T10:00:00Z",
    "universe_name": "VN100 (HOSE + HNX)",
    "exchanges": ["HOSE", "HNX"],
    "tickers_by_exchange": { "HOSE": 70, "HNX": 30 },
    "index_codes": ["VNINDEX", "VN30", "HNXINDEX"],
    "total_tickers": 100,
    "date_range": { "start": "2020-01-02", "end": "2026-12-04", "trading_days": 1727 },
    "data_mode": "ohlcv_live",
    "data_mode_note": "Computed from real historical HOSE + HNX OHLCV (data/vn_market_ohlcv.csv.gz, ...).",
    "ohlcv_recent_days": 250,
    "is_stale": false,
    "weights": {
      "vol_20d": 0.20,
      "adtv_20d_inv": 0.25,
      "amihud_20d": 0.15,
      "floor_streak": 0.20,
      "max_drawdown_250d": 0.10,
      "beta_120d": 0.10
    }
  },
  "market_overview": {
    "indices": [
      { "code": "VNINDEX", "name": "VN-Index", "close": 1653.55, "change_1d_pct": 0.23, "change_5d_pct": -0.02, "change_1m_pct": -4.59, "change_ytd_pct": -7.34 },
      { "code": "VN30", "name": "VN30", "close": 1766.97, "change_1d_pct": 0.78, "change_5d_pct": 0.77, "change_1m_pct": -5.11, "change_ytd_pct": -12.98 },
      { "code": "HNXINDEX", "name": "HNX-Index", "close": 225.67, "change_1d_pct": 0.37, "change_5d_pct": -1.07, "change_1m_pct": -12.49, "change_ytd_pct": -9.29 },
      { "code": "VN100_EW", "name": "VN100 Equal-Wt", "close": 358.6, "change_1d_pct": 0.69, "change_5d_pct": 0.03, "change_1m_pct": -5.57, "change_ytd_pct": -16.9 }
    ],
    "breadth": {
      "advances": 11,
      "declines": 17,
      "unchanged": 2,
      "ceiling_count": 0,
      "floor_count": 1,
      "avg_risk_score": 49.8,
      "high_risk_count": 5,
      "tier_counts": { "A": 10, "B": 9, "C": 6, "D": 3, "E": 2 }
    }
  },
  "sectors": [
    {
      "sector": "Financials",
      "ticker_count": 4,
      "change_1d_pct": -1.12,
      "change_5d_pct": -2.40,
      "change_1m_pct": 3.15,
      "avg_risk_score": 62.4,
      "avg_vol_20d": 38.5,
      "avg_margin_ratio": 35.0,
      "top_risk_ticker": "SHS"
    }
  ],
  "factor_heatmap": {
    "rows": ["Low Vol", "Mid Vol", "High Vol"],
    "cols": ["High Liq", "Mid Liq", "Low Liq"],
    "cells": [
      {
        "row": "Low Vol",
        "col": "High Liq",
        "count": 4,
        "avg_change_1d_pct": 0.42,
        "avg_risk_score": 28.4,
        "tickers": ["PVI", "NTP"]
      }
    ]
  },
  "scorecard": [
    {
      "ticker": "SHS",
      "company_name": "Saigon - Hanoi Securities JSC",
      "exchange": "HNX",
      "index_group": "HNX30",
      "sector": "Financials",
      "close": 15.2,
      "change_1d_pct": -2.56,
      "change_5d_pct": -6.17,
      "change_1m_pct": -4.20,
      "vol_20d": 42.3,
      "vol_60d": 39.1,
      "beta_120d": 1.48,
      "adtv_20d_bn_vnd": 118.4,
      "amihud_20d": 0.0412,
      "days_to_liquidate": 1.85,
      "max_drawdown_250d": -31.4,
      "floor_streak": 0,
      "floor_days_60d": 2,
      "is_floor_close": false,
      "is_ceiling_close": false,
      "vol_ratio_20d": 0.51,
      "high_52w_pct": -41.32,
      "is_52w_high": false,
      "is_52w_low": false,
      "risk_score": 76.8,
      "prev_risk_score_5d": 64.2,
      "score_change_5d": 12.6,
      "risk_tier": "D",
      "prev_tier_5d": "C",
      "suggested_margin_ratio": 20,
      "reasons": ["High 20D Volatility (Pct 89)", "High Beta 1.48 (Pct 93)", "Floor Days 60D: 2"],
      "pct_ranks": {
        "vol_20d": 89.0,
        "adtv_20d_inv": 20.0,
        "amihud_20d": 54.0,
        "floor_streak": 78.0,
        "max_drawdown_250d": 84.0,
        "beta_120d": 93.0
      }
    }
  ],
  "alerts": [
    {
      "id": "ALRT-20251121-SHS-01",
      "date": "2025-11-21",
      "ticker": "SHS",
      "sector": "Financials",
      "alert_type": "TIER_DOWNGRADE",
      "severity": "HIGH",
      "title": "SHS downgraded C -> D (Margin cut 30% -> 20%)",
      "value": 76.8,
      "threshold": 75.0,
      "metric_label": "Risk Score"
    }
  ],
  "price_series": {
    "VNINDEX": [ { "time": "2020-01-02", "value": 966.67 } ],
    "VN30": [ { "time": "2020-01-02", "value": 886.88 } ],
    "HNXINDEX": [ { "time": "2020-01-02", "value": 102.99 } ],
    "VN100_EW": [ { "time": "2020-01-02", "value": 100.0 } ],
    "SHS": [ { "time": "2020-01-02", "value": 2.17 } ]
  },
  "ohlcv_recent": {
    "SHS": [
      { "time": "2026-12-04", "open": 12.3, "high": 12.5, "low": 12.1, "close": 12.4, "volume": 4783800 }
    ]
  },
  "ticker_risk_history": {
    "SHS": [
      { "time": "2026-12-04", "risk_score": 43.9, "drawdown_pct": -41.3, "vol_20d": 30.5 }
    ]
  },
  "stress_test": {
    "book_summary": {
      "seed": 42,
      "total_accounts": 5000,
      "total_positions": 15056,
      "total_collateral_bn_vnd": 3938.98,
      "total_loan_bn_vnd": 1843.64,
      "avg_ltv_pct": 46.81,
      "call_threshold_ltv_pct": 70.0,
      "force_sell_threshold_ltv_pct": 85.0,
      "hnx_price_band_pct": 10.0,
      "hose_price_band_pct": 7.0,
      "price_bands_pct": { "HNX": 10.0, "HOSE": 7.0, "UPCoM": 15.0 },
      "positions_by_exchange": { "HOSE": 13590, "HNX": 1466 },
      "account_sample_size": 400
    },
    "scenarios": [
      {
        "id": "market_shock_10",
        "name": "Broad Market -10% (3 Sessions)",
        "description": "Uniform -10% equity drop across all VN100 (HOSE + HNX) collateral over 3 liquid sessions.",
        "shock_pct": -10.0,
        "floor_lock_days": 0,
        "floor_drop_pct_by_exchange": { "HNX": 0.0, "HOSE": 0.0 },
        "target_sector": "ALL",
        "tickers_in_book": 83,
        "accounts_called": 142,
        "accounts_force_sell": 28,
        "shortfall_bn_vnd": 4.12,
        "locked_collateral_bn_vnd": 0.0,
        "stressed_avg_ltv_pct": 50.98,
        "top_impacted_tickers": [
          { "ticker": "SHS", "loan_exposure_bn_vnd": 48.2, "shortfall_bn_vnd": 1.15, "accounts_hit": 34 }
        ]
      }
    ],
    "loan_book_by_ticker": [
      {
        "ticker": "SHS",
        "sector": "Financials",
        "risk_tier": "D",
        "accounts_holding": 215,
        "collateral_bn_vnd": 92.5,
        "loan_bn_vnd": 38.4,
        "avg_ltv_pct": 41.5,
        "adtv_20d_bn_vnd": 118.4,
        "ltv_distribution": [0.25, 0.35, 0.45, 0.55, 0.65]
      }
    ],
    "account_sample": [
      {
        "account_id": "ACC-0001",
        "positions": [
          { "ticker": "SHS", "sector": "Financials", "exchange": "HNX", "market_value_mn_vnd": 420.0 }
        ],
        "loan_mn_vnd": 210.0,
        "collateral_mn_vnd": 420.0,
        "ltv_pct": 50.0
      }
    ]
  },
  "validation": {
    "methodology": {
      "horizon_days": 20,
      "bad_event_rule": "Forward 20D drawdown <= -30% OR >= 3 consecutive floor-limit closes (daily return <= -9.5% on HNX)",
      "top_k_pct": 10,
      "rebalance_freq": "Monthly Walk-Forward (strictly point-in-time <= t)",
      "evaluation_periods": 60,
      "total_stock_months": 1800,
      "total_bad_events": 94
    },
    "summary": [
      {
        "model": "Margin Risk Scorecard (6-Factor)",
        "precision_at_k_pct": 18.4,
        "recall_pct": 29.8,
        "lift_vs_random": 3.52,
        "bad_events_caught": 28,
        "flagged_count": 152
      },
      {
        "model": "Baseline 1: Volatility-Only (20D)",
        "precision_at_k_pct": 14.1,
        "recall_pct": 22.3,
        "lift_vs_random": 2.70,
        "bad_events_caught": 21,
        "flagged_count": 149
      },
      {
        "model": "Baseline 2: Random Selection (Top 10%)",
        "precision_at_k_pct": 5.2,
        "recall_pct": 10.0,
        "lift_vs_random": 1.0,
        "bad_events_caught": 9,
        "flagged_count": 180
      }
    ],
    "monthly_series": [
      {
        "time": "2021-01-29",
        "scorecard_precision": 33.3,
        "vol_precision": 0.0,
        "bad_event_rate": 6.7
      }
    ],
    "legacy_walkforward": {
      "transaction_cost_bps": 25,
      "strategies": [
        { "name": "Walk-Forward Momentum (12M, net)", "cagr_pct": 12.4, "sharpe": 0.72, "max_drawdown_pct": -38.1 },
        { "name": "Walk-Forward Low-Beta (net)", "cagr_pct": 9.8, "sharpe": 0.68, "max_drawdown_pct": -29.4 },
        { "name": "HNX-Index Benchmark", "cagr_pct": 14.1, "sharpe": 0.64, "max_drawdown_pct": -61.2 }
      ]
    }
  },
  "briefs": [
    {
      "date": "2025-11-21",
      "generated_at": "2025-11-22T07:30:00+07:00",
      "status": "FRESH",
      "headline": "HNX-Index -0.82% | Breadth 11/17 | 3 New Risk Alerts",
      "indices_summary": [
        { "code": "HNXINDEX", "close": 225.4, "change_pct": -0.82 }
      ],
      "breadth": { "advances": 11, "declines": 17, "unchanged": 2, "ceiling": 0, "floor": 1 },
      "top_sectors": [{ "sector": "Energy", "change_pct": 1.24 }],
      "bottom_sectors": [{ "sector": "Real Estate", "change_pct": -2.18 }],
      "top_turnover": [{ "ticker": "SHS", "value_bn_vnd": 142.5, "change_pct": -2.56 }],
      "unusual_signals": [
        { "ticker": "CEO", "signal": "52W_LOW_APPROACH", "detail": "Within 3.2% of 52W low; Vol 20D 48.2%" }
      ],
      "risk_alerts": [
        { "ticker": "SHS", "alert_type": "TIER_DOWNGRADE", "detail": "Downgraded C -> D (Score 76.8)" }
      ],
      "guarded_summary": {
        "text": "HNX-Index declined -0.82% to 225.40 with negative breadth (11 advancers vs 17 decliners)...",
        "guard_passed": true,
        "checked_numbers": ["0.82", "225.40", "11", "17"],
        "rejected_numbers": []
      },
      "html": "<!doctype html>..."
    }
  ],
  "pipeline": {
    "runs": [
      {
        "run_id": "run-20251121-1630",
        "date": "2025-11-21",
        "step": "gold_build",
        "rows_in": 44010,
        "rows_out": 43998,
        "rows_quarantined": 12,
        "duration_s": 3.42,
        "status": "SUCCESS"
      }
    ],
    "quarantine_sample": [
      {
        "source_table": "bronze.cafef_ohlcv",
        "key": "VN30|2026-11-13",
        "check_name": "ohlc_envelope_violation",
        "observed_value": "O 1833.32 H 847.54 L 1831.36 C 1844.91",
        "run_date": "2026-12-04",
        "exchange": "HOSE",
        "repaired_from_fallback": true
      }
    ],
    "summary": {
      "success_rate_pct": 100.0,
      "avg_duration_s": 1.34,
      "total_rows_processed": 176597,
      "total_quarantined": 126,
      "total_repaired": 126
    },
    "band_anomalies": {
      "band_breach_sessions": 416,
      "corporate_action": 269,
      "venue_band_or_transfer": 142,
      "unadjusted_outlier": 5,
      "transfer_tickers": { "SHB": 39, "VIX": 27 },
      "outlier_abs_pct": 15.5,
      "raw_gt15": 138
    }
  }
}
```

### Additive field notes

- `ohlcv_recent` (`ohlcv_live` only) holds the last `meta.ohlcv_recent_days` (250, about 1Y) sessions of RAW traded `open/high/low/close` (thousand VND) and order-matched `volume` (shares) per ticker, for the `[SEC]` candlestick + volume histogram. `price_series` stays on `adj_close`.
- `ticker_risk_history` holds the last 200 sessions per ticker, with values rounded to 1 decimal in `ohlcv_live` to keep the bundle lean.
- `pipeline.quarantine_sample` contains real CafeF rows rejected by the crawler's OHLC envelope / sanity validator (`data/vn_market_ohlcv_quarantine.csv`), each repaired from the VNDirect fallback.
- `briefs[].unusual_signals[].signal` is one of `FLOOR_LIMIT_HIT`, `CEILING_LIMIT_HIT`, `VOLUME_SPIKE` (`vol_ratio_20d >= 3.0`), `52W_LOW`, `52W_HIGH`, `DEEP_DRAWDOWN`, `VOLATILITY_SURGE` (priority order, one per ticker, at most 6). `briefs[].indices_summary` lists `VNINDEX`, `VN30`, `HNXINDEX`, `VN100_EW`.
- `stress_test.scenarios[].id` values are `market_shock_10`, `re_fin_floor_lock`, `vn_crash_2022_2023`. The replay scenario also carries `ticker_shocks_pct` and `replay_window`.
- `validation.by_exchange` breaks the scorecard's Top-10% flags down by exchange. `validation.legacy_walkforward.low_beta_top_holdings` is a liquidity disclosure for the unconstrained Low-Beta audit.

---

## Phase 1 Point-in-Time Market & Risk Datasets

All Phase 1 datasets enforce strict provenance (`source_url` / `source` non-null HTTP(S) URL, UTC `fetched_at` where applicable), zero look-ahead visibility keys, and zero duplicate primary keys. Verified automatically by `tests/test_data_contracts_phase1.py`.

### 1. Official Non-Marginable Lists (`data/margin_ineligible_lists.csv`)

- **Producers:** `ingestion/margin_lists/hnx.py`, `ingestion/margin_lists/hose.py`, canonical schema & PIT query helper `ineligible_at(...)` in `ingestion/margin_lists/store.py`.
- **Audit sidecar:** `data/margin_lists_audit.json` (HNX top-level + `hose` nested metrics).
- **Point-in-time key:** `announce_date` (strictly unknown before `announce_date`, regardless of `effective_date`).
- **Primary key:** `(announce_date, exchange, ticker, list_type)`.

| Column | Type | Constraints |
|---|---|---|
| `announce_date` | `string` (ISO `YYYY-MM-DD`) | Non-null; PIT visibility key |
| `effective_date` | `string` (ISO `YYYY-MM-DD`) | Non-null |
| `exchange` | `string` | `HNX \| HOSE` |
| `ticker` | `string` | Non-empty uppercase symbol |
| `list_type` | `string` | `full_list \| addition \| removal` (content-classified via `config/data_sources.yml → margin_lists.full_list_overlap_min`) |
| `reason_code` | `string` | Non-empty pipe-separated canonical code(s) |
| `reason_text` | `string` | Normalized Vietnamese exchange reason text |
| `source_url` | `string` | Non-null HTTP(S) source URL |
| `fetched_at` | `string` (ISO UTC `YYYY-MM-DDTHH:MM:SSZ`) | Non-null |
| `parse_method` | `string` | `xlsx \| xls \| json \| pdf_text \| ocr` |

### 2. Full-Market Universe History (`data/full_market/universe_history.csv`)

- **Producer:** `ingestion/full_market.py` (`--build-universe`).
- **Primary key:** `(ticker, exchange, valid_from)`.

| Column | Type | Constraints |
|---|---|---|
| `ticker` | `string` | Non-empty uppercase symbol |
| `exchange` | `string` | `HOSE \| HNX \| UPCoM` (stored uppercase `UPCOM`) |
| `valid_from` | `string` (ISO `YYYY-MM-DD`) | First trading date on `exchange` (empty if unknown) |
| `valid_to` | `string` (ISO `YYYY-MM-DD`) | Empty while currently listed; closed on exchange transfer / delisting / UPCoM exit |
| `source` | `string` | Non-null HTTP(S) exchange directory endpoint URL |

### 3. Full-Market Monthly OHLCV (`data/full_market/year=YYYY/month=MM.parquet`)

- **Producer:** `ingestion/full_market.py` (`--backfill`, `--merge-shards`, `--daily`); reader `load_full_market(start, end)`.
- **Audit & quarantine sidecars:** `data/full_market_audit.json`, `data/full_market_quarantine.csv`.
- **Storage format:** Monthly-partitioned Apache Parquet (Zstandard level 3, deterministic ordering so identical data yields byte-identical files).
- **Primary key:** `(ticker, date)` globally across all partitions; every row's `date` must match its `year=YYYY/month=MM` folder.

| Column | Parquet Type | Constraints |
|---|---|---|
| `date` | `string` (ISO `YYYY-MM-DD`) | Matches partition `YYYY-MM`; completed ICT sessions only |
| `ticker` | `string` | Non-empty uppercase symbol |
| `exchange` | `string` | `HOSE \| HNX \| UPCOM` valid at `date` per `universe_history.csv` |
| `open`, `high`, `low`, `close`, `adj_close` | `double` (`float64`) | Finite, strictly `> 0`; `low <= min(open, close)` and `max(open, close) <= high` (thousand VND) |
| `volume`, `value_vnd` | `int64` | `>= 0` (order-matched shares and VND value) |
| `source` | `string` | `cafef \| vndirect_gapfill` |
| `source_url` | `string` | Non-null HTTP(S) API endpoint URL |
| `fetched_at` | `string` (ISO UTC `YYYY-MM-DDTHH:MM:SSZ`) | Non-null; preserved on unchanged rows |

### 4. Disclosures & Trading-Status Events (`data/disclosure_events.csv`)

- **Producer:** `ingestion/disclosures.py`; PIT helper `events_known_at(events, as_of, lookback_days)`.
- **Audit sidecar:** `data/disclosures_audit.json`.
- **Point-in-time key:** `event_date` (strictly `<= as_of`).
- **Primary key:** `(event_date, ticker, exchange, event_type, source_url, detail)`.

| Column | Type | Constraints |
|---|---|---|
| `event_date` | `string` (ISO `YYYY-MM-DD`) | Non-null; PIT visibility key |
| `ticker` | `string` | Non-empty uppercase symbol |
| `exchange` | `string` | `HOSE \| HNX \| UPCOM` |
| `event_type` | `string` | `warning \| control \| restriction \| suspension \| audit_qualified \| audit_disclaimer \| audit_adverse \| late_filing \| loss_after_tax` |
| `detail` | `string` | Non-empty normalized notice title / status summary |
| `source_url` | `string` | Non-null HTTP(S) source URL |
| `fetched_at` | `string` (ISO UTC `YYYY-MM-DDTHH:MM:SSZ`) | Non-null |

### 5. Point-in-Time Financial Statements (`data/financials_pit.csv`)

- **Producer:** `ingestion/disclosures.py` (Vietcap IQ `INCOME_STATEMENT`); PIT helper `financials_known_at(financials, as_of)`.
- **Point-in-time key:** `public_date` (strictly invisible before `public_date`, regardless of fiscal `period`).
- **Primary key:** `(ticker, period)`.

| Column | Type | Constraints |
|---|---|---|
| `ticker` | `string` | Non-empty uppercase symbol |
| `period` | `string` | Matches `^\d{4}(?:Q[1-4])?$` (quarterly `YYYYQn` or annual `YYYY`) |
| `public_date` | `string` (ISO `YYYY-MM-DD`) | Non-null; PIT visibility key |
| `revenue`, `net_income`, `net_income_parent` | `float64` (nullable) | VND values from income statement |
| `source_url` | `string` | Non-null HTTP(S) Vietcap IQ endpoint URL |
| `fetched_at` | `string` (ISO UTC `YYYY-MM-DDTHH:MM:SSZ`) | Non-null |

### 6. Daily SSI Trading-Status Archive (`data/status_snapshots/YYYY-MM-DD.json`)

- **Producer:** `ingestion/disclosures.py` (`archive_ssi_status_snapshot`); written only when the HOSE+HNX `adminStatus`/`tradingStatus` map changes relative to the latest archived snapshot.
- **Schema:** Top-level JSON keys `snapshot_date` (`YYYY-MM-DD`, matching filename), `fetched_at` (ISO UTC), `ticker_count` (`int == len(statuses)`), `non_normal_count` (`int`), and `statuses` mapping `{TICKER: {exchange, adminStatus, tradingStatus, stockType}}`.

### 7. Corporate Actions (`data/corporate_actions.csv`)

- **Producer:** `ingestion/corporate_actions.py`; adjustment verification helper `check_adjustment(ohlcv, actions, tol_pct)` using `config/data_sources.yml → corporate_actions.tol_pct` (`0.75%`).
- **Audit sidecar:** `data/corporate_actions_audit.json` (reports observed vs theoretical ex-date `adj_close` mismatches; never auto-fixes OHLCV).
- **Primary key:** `(ex_date, ticker, action_type, ratio_or_amount)`.

| Column | Type | Constraints |
|---|---|---|
| `ex_date` | `string` (ISO `YYYY-MM-DD`) | Non-null ex-rights / ex-dividend date (`GDKHQ`) |
| `ticker` | `string` | Non-empty uppercase symbol |
| `action_type` | `string` | `cash_dividend \| stock_dividend \| bonus \| rights \| split` |
| `ratio_or_amount` | `string` | Non-empty normalized ratio or VND/share amount (e.g. `1000 VND/share`, `100:15`, `1:1 @ 10000 VND`) |
| `source_url` | `string` | Non-null HTTP(S) CafeF event URL |
| `fetched_at` | `string` (ISO UTC `YYYY-MM-DDTHH:MM:SSZ`) | Non-null |

---

## Phase 3 Risk Desk Export Contract (`desk-export/1`)

- **Producer & verifier:** `risk/desk/export.py` (`build_export`, `verify_export_artifact`); registered atomically in PostgreSQL via `desk_register_export` and downloaded from `/api/desk/workspaces/{workspace_id}/exports/{export_id}/files/{filename}` without recomputation.
- **No vendor compatibility claim:** `desk-export/1` is our own documented, self-contained CSV + JSON + SHA-256 manifest schema designed for auditability and reproducible desk workflows. It makes **no claim of compatibility with any third-party brokerage core system or vendor file format**.

### Package kinds & approval gates

| `package_kind` | Files included | Gate & access rules |
|---|---|---|
| `approved_batch` | `policy.csv`, `policy.json`, `calls.csv`, `calls.json`, `manifest.json` | Authenticated `maker` or `checker` only. Requires a checker-approved (`approved` or `exported`) non-bootstrap batch, matching `policy_id` and `as_of` on `call_snapshot_id`, and passing current regulatory exclusion re-validation. `draft`/`submitted`/`rejected`/`bootstrap` exports and mismatched snapshots return HTTP `409`. If `workspace.current_policy_id` has since advanced, historical exports are offered only when regulatory validation still passes **and** a distinct immutable historical artifact built with `historical_policy: true` exists (so downloaded `manifest.json`, `policy.json`, and `calls.json` accurately declare `historical_policy: true` without rewriting retained current-era artifacts; otherwise registration returns HTTP `409`). |
| `call_only` | `calls.csv`, `calls.json`, `manifest.json` (policy files omitted) | Operational call list under the workspace's latest approved policy (`current_policy_id`). Needs **no checker batch approval**; available to authenticated roles and read-only visitors (server assigns the visitor audit actor; `Idempotency-Key` UUID required; cannot mutate policy state). |

### Encoding, units, ordering, and CSV safety

- **Encoding & line endings:** UTF-8 **without BOM**, LF (`\n`) line endings only, standard RFC-4180 minimal CSV quoting.
- **JSON canonicalization:** Sorted keys, compact deterministic formatting, trailing LF, **finite numbers only** (`NaN`/`Infinity` prohibited).
- **Units & nulls:**
  - `ratio_pct`: margin ratio in percentage points `[0, 50]` (`50` stays `50`, not `0.5`).
  - Monetary columns (`*_vnd`): exact integer VND (`25000000` stays `25000000`, never floats).
  - Nullable LTV (`ltv_now`, `ltv_stress` when `zero_capacity=true` or `data_quality=DATA_MISSING`): empty string `""` in CSV, `null` in JSON.
  - `zero_capacity`: `"true"` / `"false"` in CSV, JSON boolean in JSON.
- **Deterministic row order:**
  - `policy.csv` / `policy.json`: `(exchange, ticker)` ascending.
  - `calls.csv` / `calls.json`: warnings first (`shortfall_vnd` descending, `FORCE_SELL` before `MARGIN_CALL`, `account_id` ascending), followed by `DATA_MISSING` (`account_id` ascending), followed by `OK` (`account_id` ascending).
- **Formula-injection defense:** Every string cell and metadata string is checked via `risk.book_analyzer.validate_no_formula_injection`; strings starting with `=`, `+`, `-`, `@`, `\t`, or `\r` (even after leading whitespace, e.g. `=1+1` or ` @SUM(A1)`) are rejected.
- **Immutability & idempotency:** Exact payload bytes are stored in `export_artifacts` (immutable; never rewritten even if a subsequent official exclusion blocks new exports). Retrying a registration with the same `Idempotency-Key` returns HTTP `200` (`replayed: true`), byte-identical payloads, and creates no duplicate audit event; reusing a key with different parameters returns HTTP `409`.

### 1. `policy.csv` (`approved_batch` only)

| Column | Type | Notes |
|---|---|---|
| `schema_version` | `string` | `desk-export/1` |
| `workspace_id` | `string` (UUID) | Workspace scope |
| `batch_id` | `string` (UUID) | Approved batch ID |
| `policy_id` | `string` (UUID) | Immutable policy version ID |
| `policy_version` | `integer` | Monotonic workspace policy version (`>= 2` for approved batches) |
| `as_of` | `string` (`YYYY-MM-DD`) | Asia/Ho_Chi_Minh business date |
| `exchange` | `string` | `HOSE \| HNX \| UPCoM` |
| `ticker` | `string` | Uppercase symbol |
| `ratio_pct` | `number` | Percentage points in `[0, 50]` (`50` stays `50`) |

### 2. `calls.csv` (`approved_batch` and `call_only`)

| Column | Type | Notes |
|---|---|---|
| `schema_version` | `string` | `desk-export/1` |
| `workspace_id` | `string` (UUID) | Workspace scope |
| `snapshot_id` | `string` (UUID) | `call_snapshots.id` |
| `policy_id` | `string` (UUID) | Approved policy version ID used to compute warnings |
| `as_of` | `string` (`YYYY-MM-DD`) | Asia/Ho_Chi_Minh business date |
| `account_id` | `string` | Synthetic account identifier (formula-injection validated) |
| `loan_vnd` | `integer` | Exact integer VND |
| `approved_collateral_now_vnd` | `integer` | Exact integer VND under approved ratios |
| `approved_collateral_stress_vnd` | `integer` | Exact integer VND after 1-session exchange-band stress |
| `ltv_now` | `number \| ""` | Finite desk LTV (`approved_collateral` basis) or empty when null |
| `ltv_stress` | `number \| ""` | Finite stressed desk LTV or empty when null |
| `status_now` | `string` | `OK \| MARGIN_CALL \| FORCE_SELL \| DATA_MISSING` |
| `status_stress` | `string` | `OK \| MARGIN_CALL \| FORCE_SELL \| DATA_MISSING` |
| `shortfall_vnd` | `integer` | Cash repayment amount in exact integer VND (`25000000` stays `25000000`) |
| `zero_capacity` | `string` | `true \| false` |
| `data_quality` | `string` | `OK \| DATA_MISSING` |

### 3. JSON envelopes (`policy.json`, `calls.json`) and `manifest.json`

- `policy.json` and `calls.json` wrap `records` (matching the exact CSV record fields with native JSON types) together with provenance metadata: `schema_version`, `package_kind`, `workspace_id`, `batch_id`, `policy_id`, `policy_version`, `snapshot_id`, `as_of`, `book_id`, `run_id`, `data_mode`, `synthetic`, `ltv_basis`, `config_hash`, `model_version`, `historical_policy`, and fixed UTC `snapshot_timestamp`.
- `manifest.json` records `schema_version`, `package_kind`, `workspace_id`, `batch_id`, `policy_id`, `policy_version`, `call_snapshot_id`, `snapshot_id`, `as_of`, `historical_policy`, `snapshot_timestamp`, and `files`: a sorted list of `{filename, byte_count, sha256}` (64-character lowercase hexadecimal SHA-256 of final payload bytes). **`manifest.json` is excluded from its own `files` hash list.** Downloading any file verifies its exact stored bytes against `manifest.json` before serving.

---

## Desk Workflow Lifecycle, Unattended Publishing & Demo Sandbox Contract (Phase 3 Task 6)

- **Unattended daily publish** (`scripts/build_desk_state.py`, triggered in `.github/workflows/daily_phase1_heavy.yml` after the full-market OHLCV refresh on trusted `main`):
  - Completes the `system` workspace run first, then refreshes the active `demo` workspace against its own `current_policy_id` without overwriting demo approvals.
  - Reports stale full-market sessions explicitly (`requested_as_of`, `effective_as_of`, `latest_market_session`, `is_stale_session`, `session_lag_days`) and never stamps a stale session as today.
  - Persists `desk_runs`, `proposals`, frozen `loan_books`, `call_snapshots`, and prebuilt `export_artifacts` atomically via compare-and-swap SQL RPC `public.desk_publish_run`. Prebuilt export artifacts are never downloadable until registered in `exports`.
  - Never trains ML models in refresh jobs and never commits account or workflow state to Git. Works independently when Databricks triggers are unavailable.
- **Queued approval refresh & Postgres rate limits** (`desk_refresh.yml`, `api/desk_routes.py`):
  - Batch approval persists a `recompute_calls` job in `desk_jobs` inside the approval transaction before invoking `dispatch_desk_refresh(job_id)`. Dispatch sends only the committed `job_id` to fixed workflow `desk_refresh.yml` using a server-only token (`DESK_GITHUB_DISPATCH_TOKEN`, `DESK_GITHUB_REPOSITORY`).
  - Pinned limits in `config/desk_workflow.yml` (`lifecycle`): `mutation_per_user_per_minute: 30`, `dispatch_min_interval_seconds: 600`, `max_dispatches_per_workspace_per_day: 12`, `max_job_attempts: 3`. Counters persist in `public.desk_rate_limits` across API restarts. Excess or failed dispatches remain queued for the hourly recovery cron (`23 * * * *`), which runs a stdlib-only `--check-pending` precheck before installing dependencies.
  - Queue and paused-job statuses are exposed via `GET /api/desk/workspaces/{workspace_id}/jobs` and `GET /api/desk/workspaces/{workspace_id}/calls` (`202 recomputing` until a snapshot matches `current_policy_id`).
- **Nightly demo sandbox rotation & 7-day retention** (`scripts/reset_desk_sandbox.py`, `.github/workflows/desk_sandbox_reset.yml` at `17 17 * * *` UTC = `00:17 ICT`):
  - Executes owner-only SQL procedures `public.desk_rotate_demo(p_now)` and `public.desk_purge_retired_demo(p_now)` exclusively via dedicated `DESK_MAINTENANCE_DATABASE_URL` (never `SUPABASE_SERVICE_ROLE_KEY`).
  - Clones system state into a new active demo generation with fresh IDs, explicit provenance, carried-over demo memberships, zero falsified demo decisions, and fresh `maintenance` audit genesis (never impersonating `checker`/`maker`), atomically swapping active generation and retiring the prior demo workspace.
  - Retains retired demo workspaces for 7 full days (`retired_at >= p_now - interval '7 days'`) and purges only strictly older expired demo workspaces (`retired_at < p_now - interval '7 days'`) by detaching and dropping the expired demo workspace's entire `audit_log` partition before deleting its workspace data. System workspace data is never modified or purged.

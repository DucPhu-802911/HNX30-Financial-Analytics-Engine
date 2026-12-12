"""Unit, anti-leakage, and property tests for Task 2: Point-in-time feature builder.

Covers:
  - Feature schema, exact reuse of `risk/metrics.py`, disclosure counts, status flags,
    financials (1q/2q/4q NI, consecutive loss quarters, revenue YoY), listing age,
    other-exchange list flag, and 8-quarter list history.
  - Dropping rows with missing price history and counting them in audit (never filled).
  - Review Focus 1: a list announced after `t` (even 1 day after `t` with effective_date == t)
    must not change any feature at `t`.
  - Review Focus 2: a financial statement for quarter Q is invisible strictly before its `public_date`.
  - Property test: on a random ticker sample from real data, appending real + adversarial rows
    dated strictly after `t` across OHLCV, disclosures, financials, and lists never changes
    any feature at `<= t`.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ingestion.disclosures import DEFAULT_EVENTS_PATH, DEFAULT_FINANCIALS_PATH  # noqa: E402
from ingestion.full_market import load_full_market, load_universe_history  # noqa: E402
from ingestion.margin_lists.store import load_lists  # noqa: E402
from risk.marginability.features import build_features  # noqa: E402
from risk.metrics import compute_ohlcv_live_metrics  # noqa: E402


def _synthetic_ohlcv(
    tickers: list[tuple[str, str]],
    start: date = date(2024, 1, 2),
    n_days: int = 300,
) -> pd.DataFrame:
    """Create clean synthetic business-day OHLCV + VNINDEX/HNXINDEX."""
    bdays = pd.bdate_range(start=start, periods=n_days)
    rng = np.random.default_rng(7)
    rows = []
    for tk, ex in list(tickers) + [("VNINDEX", "HOSE"), ("HNXINDEX", "HNX")]:
        px = 20.0 if tk not in ("VNINDEX", "HNXINDEX") else 1200.0
        for dt in bdays:
            ret = float(rng.normal(0.0005, 0.015))
            ret = max(min(ret, 0.05), -0.05)
            px = max(1.0, px * (1.0 + ret))
            vol = 100_000 if tk not in ("VNINDEX", "HNXINDEX") else 0
            val = int(round(px * 1000.0 * vol))
            rows.append(
                {
                    "date": dt,
                    "ticker": tk,
                    "exchange": ex,
                    "open": round(px * 0.995, 2),
                    "high": round(px * 1.01, 2),
                    "low": round(px * 0.99, 2),
                    "close": round(px, 2),
                    "adj_close": round(px, 2),
                    "volume": vol,
                    "value_vnd": val,
                    "source": "synthetic",
                }
            )
    return pd.DataFrame(rows)


def _list_row(
    announce_date: str,
    exchange: str,
    ticker: str,
    list_type: str = "full_list",
    effective_date: str | None = None,
) -> dict[str, str]:
    return {
        "announce_date": announce_date,
        "effective_date": effective_date or announce_date,
        "exchange": exchange,
        "ticker": ticker,
        "list_type": list_type,
        "reason_code": "loss_after_tax",
        "reason_text": "test",
        "source_url": "https://example.test/list",
        "fetched_at": "2026-12-12T00:00:00Z",
        "parse_method": "xlsx",
    }


def _event_row(event_date: str, ticker: str, exchange: str, event_type: str) -> dict[str, str]:
    return {
        "event_date": event_date,
        "ticker": ticker,
        "exchange": exchange,
        "event_type": event_type,
        "detail": f"{ticker} {event_type}",
        "source_url": f"https://example.test/ev/{ticker}/{event_date}/{event_type}",
        "fetched_at": "2026-12-12T00:00:00Z",
    }


def _fin_row(
    ticker: str,
    period: str,
    public_date: str,
    revenue_bn: float,
    ni_bn: float,
) -> dict[str, object]:
    return {
        "ticker": ticker,
        "period": period,
        "public_date": public_date,
        "revenue": revenue_bn * 1e9,
        "net_income": ni_bn * 1e9,
        "net_income_parent": ni_bn * 1e9,
        "source_url": f"https://example.test/fin/{ticker}",
        "fetched_at": "2026-12-12T00:00:00Z",
    }


def test_feature_values_and_reuse_of_risk_metrics() -> None:
    as_of = date(2025, 1, 6)
    ohlcv = _synthetic_ohlcv([("AAA", "HOSE"), ("BBB", "HOSE")], start=date(2024, 1, 2), n_days=280)
    labels = pd.DataFrame(
        [
            {"as_of": as_of, "exchange": "HOSE", "ticker": "AAA", "eligible": True, "newly_added_next": 1, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 3), "exclusion_reason": ""},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "BBB", "eligible": True, "newly_added_next": 0, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 3), "exclusion_reason": ""},
        ]
    )
    universe = pd.DataFrame(
        [
            {"ticker": "AAA", "exchange": "HOSE", "valid_from": "2020-01-06", "valid_to": "", "source": "https://example.test"},
            {"ticker": "BBB", "exchange": "HOSE", "valid_from": "2022-01-06", "valid_to": "", "source": "https://example.test"},
        ]
    )
    events = pd.DataFrame(
        [
            # AAA: warning 200d ago, escalated to control 30d ago, late_filing 120d ago
            _event_row("2024-06-20", "AAA", "HOSE", "warning"),
            _event_row("2024-12-07", "AAA", "HOSE", "control"),
            _event_row("2024-09-08", "AAA", "HOSE", "late_filing"),
            # Future event (must be ignored)
            _event_row("2025-01-07", "AAA", "HOSE", "suspension"),
        ]
    )
    financials = pd.DataFrame(
        [
            _fin_row("AAA", "2023Q3", "2023-10-30", 100.0, 10.0),
            _fin_row("AAA", "2023Q4", "2024-01-30", 120.0, 5.0),
            _fin_row("AAA", "2024Q1", "2024-04-28", 110.0, 2.0),
            _fin_row("AAA", "2024Q2", "2024-07-30", 90.0, -4.0),
            _fin_row("AAA", "2024Q3", "2024-10-30", 80.0, -6.0),
            _fin_row("AAA", "2023", "2024-03-30", 400.0, 20.0),
        ]
    )
    lists = pd.DataFrame(
        [
            # AAA appeared on 2 of the last 8 HOSE full lists <= as_of
            _list_row("2024-01-03", "HOSE", "AAA", "full_list"),
            _list_row("2024-04-03", "HOSE", "AAA", "full_list"),
            _list_row("2024-07-03", "HOSE", "CCC", "full_list"),
            _list_row("2024-10-03", "HOSE", "CCC", "full_list"),
            _list_row("2025-01-06", "HOSE", "CCC", "full_list"),
            # AAA is currently on HNX's list as of 2025-01-06 (other exchange)
            _list_row("2025-01-05", "HNX", "AAA", "full_list"),
        ]
    )

    feats = build_features(
        labels,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=events,
        financials=financials,
        lists=lists,
        universe_history=universe,
    )

    assert len(feats) == 2
    assert list(feats.columns[:3]) == ["as_of", "exchange", "ticker"]

    # Verify exact match with risk/metrics.py on the <= as_of slice
    expected_m, _ = compute_ohlcv_live_metrics(ohlcv.loc[ohlcv["date"] <= pd.Timestamp(as_of)])
    aaa_m = expected_m.loc[expected_m["ticker"] == "AAA"].iloc[-1]
    aaa = feats.loc[feats["ticker"] == "AAA"].iloc[0]

    for col in ("vol_20d", "adtv_20d_bn_vnd", "amihud_20d", "floor_streak", "floor_days_60d", "max_drawdown_250d", "beta_120d", "close"):
        np.testing.assert_allclose(float(aaa[col]), float(aaa_m[col]), rtol=0.0, atol=1e-12, equal_nan=True)

    # Disclosure counts across 90 / 180 / 365 windows
    assert int(aaa["ev_control_90d"]) == 1
    assert int(aaa["ev_warning_90d"]) == 0
    assert int(aaa["ev_warning_365d"]) == 1
    assert int(aaa["ev_late_filing_180d"]) == 1
    assert int(aaa["ev_suspension_90d"]) == 0  # future event ignored!

    # Latest status escalated from warning -> control
    assert int(aaa["status_control"]) == 1
    assert int(aaa["status_warning"]) == 0
    assert int(aaa["status_restriction"]) == 0
    assert int(aaa["status_suspension"]) == 0

    # Financials: last 1/2/4 quarters (-6, -6+-4=-10, -6+-4+2+5=-3), consecutive losses = 2, rev YoY = (80-100)/100 = -0.20
    assert pytest.approx(float(aaa["fin_net_income_1q_bn"]), abs=1e-9) == -6.0
    assert pytest.approx(float(aaa["fin_net_income_2q_bn"]), abs=1e-9) == -10.0
    assert pytest.approx(float(aaa["fin_net_income_4q_bn"]), abs=1e-9) == -3.0
    assert int(aaa["fin_consecutive_loss_quarters"]) == 2
    assert pytest.approx(float(aaa["fin_revenue_yoy"]), abs=1e-9) == -0.20

    # Listing age, other exchange flag, 8-quarter membership count
    assert int(aaa["days_since_listing"]) == (date(2025, 1, 6) - date(2020, 1, 6)).days
    assert int(aaa["on_other_exchange_list"]) == 1
    assert int(aaa["times_on_list_8q"]) == 2

    bbb = feats.loc[feats["ticker"] == "BBB"].iloc[0]
    assert int(bbb["on_other_exchange_list"]) == 0
    assert int(bbb["times_on_list_8q"]) == 0


def test_missing_price_history_dropped_and_counted() -> None:
    as_of = date(2025, 1, 6)
    ohlcv = _synthetic_ohlcv([("AAA", "HOSE")], start=date(2024, 6, 3), n_days=160)
    # Add future-only rows for FUTP (only after as_of -> must also be dropped!)
    fut_rows = _synthetic_ohlcv([("FUTP", "HOSE")], start=date(2025, 1, 7), n_days=20)
    fut_rows = fut_rows.loc[fut_rows["ticker"] == "FUTP"]
    ohlcv_all = pd.concat([ohlcv, fut_rows], ignore_index=True)

    labels = pd.DataFrame(
        [
            {"as_of": as_of, "exchange": "HOSE", "ticker": "AAA", "eligible": True, "newly_added_next": 0, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 3), "exclusion_reason": ""},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "NOPX", "eligible": True, "newly_added_next": 1, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 3), "exclusion_reason": ""},
            {"as_of": as_of, "exchange": "HOSE", "ticker": "FUTP", "eligible": True, "newly_added_next": 0, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 3), "exclusion_reason": ""},
        ]
    )
    audit: dict[str, object] = {}
    feats = build_features(
        labels,
        ohlcv=ohlcv_all,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=pd.DataFrame(),
        universe_history=pd.DataFrame(),
        audit=audit,
    )

    assert list(feats["ticker"]) == ["AAA"]
    assert audit["rows_in"] == 3
    assert audit["rows_out"] == 1
    assert audit["dropped_missing_price"] == 2
    assert set(audit["tickers_missing_price_history"]) == {"NOPX", "FUTP"}


def test_review_focus_1_next_list_announced_one_day_after_t_does_not_change_any_feature() -> None:
    """Review Focus 1: a next list announced 1 day after `t` (even with effective_date == t)
    must not change ANY feature at `t`."""
    t = date(2025, 1, 5)
    ohlcv = _synthetic_ohlcv([("AAA", "HOSE")], start=date(2024, 1, 2), n_days=280)
    labels = pd.DataFrame(
        [
            {"as_of": t, "exchange": "HOSE", "ticker": "AAA", "eligible": True, "newly_added_next": 1, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 5), "exclusion_reason": ""},
        ]
    )
    lists_base = pd.DataFrame([_list_row("2025-01-05", "HOSE", "ZZZ", "full_list")])
    lists_with_next_one_day_later = pd.concat(
        [
            lists_base,
            pd.DataFrame(
                [
                    _list_row("2025-01-06", "HOSE", "AAA", "full_list", effective_date="2025-01-05"),
                    _list_row("2025-01-06", "HOSE", "AAA", "addition", effective_date="2025-01-05"),
                    _list_row("2025-01-06", "HNX", "AAA", "full_list", effective_date="2025-01-05"),
                ]
            ),
        ],
        ignore_index=True,
    )

    f_base = build_features(
        labels,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=lists_base,
        universe_history=pd.DataFrame(),
    )
    f_future = build_features(
        labels,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=lists_with_next_one_day_later,
        universe_history=pd.DataFrame(),
    )

    pd.testing.assert_frame_equal(f_base, f_future)
    assert int(f_future["times_on_list_8q"].iloc[0]) == 0
    assert int(f_future["on_other_exchange_list"].iloc[0]) == 0


def test_review_focus_2_financials_strictly_respect_public_date() -> None:
    """Review Focus 2: financial statement for quarter Q must NOT be used before `public_date`."""
    ohlcv = _synthetic_ohlcv([("AAA", "HOSE")], start=date(2024, 1, 2), n_days=300)
    financials = pd.DataFrame(
        [
            _fin_row("AAA", "2024Q3", "2024-10-30", 200.0, 100.0),
            # 2024Q4 ended 2024-12-31, but was NOT published until 2025-01-25!
            _fin_row("AAA", "2024Q4", "2025-01-25", 150.0, -500.0),
        ]
    )
    labels = pd.DataFrame(
        [
            {"as_of": date(2025, 1, 5), "exchange": "HOSE", "ticker": "AAA", "eligible": True, "newly_added_next": 1, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 5), "exclusion_reason": ""},
            {"as_of": date(2025, 1, 24), "exchange": "HOSE", "ticker": "AAA", "eligible": True, "newly_added_next": 1, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 5), "exclusion_reason": ""},
            {"as_of": date(2025, 1, 25), "exchange": "HOSE", "ticker": "AAA", "eligible": True, "newly_added_next": 1, "removed_next": pd.NA, "next_list_announce_date": date(2025, 4, 5), "exclusion_reason": ""},
        ]
    )

    feats = build_features(
        labels,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=financials,
        lists=pd.DataFrame(),
        universe_history=pd.DataFrame(),
    ).set_index("as_of")

    # Strictly before public_date (2025-01-05 and 2025-01-24): only 2024Q3 (+100B) is visible
    for dt in (date(2025, 1, 5), date(2025, 1, 24)):
        assert pytest.approx(float(feats.loc[dt, "fin_net_income_1q_bn"]), abs=1e-9) == 100.0
        assert int(feats.loc[dt, "fin_consecutive_loss_quarters"]) == 0
        assert pd.isna(feats.loc[dt, "fin_net_income_2q_bn"])

    # On public_date (2025-01-25): 2024Q4 (-500B) becomes visible
    assert pytest.approx(float(feats.loc[date(2025, 1, 25), "fin_net_income_1q_bn"]), abs=1e-9) == -500.0
    assert pytest.approx(float(feats.loc[date(2025, 1, 25), "fin_net_income_2q_bn"]), abs=1e-9) == -400.0
    assert int(feats.loc[date(2025, 1, 25), "fin_consecutive_loss_quarters"]) == 1


def test_property_future_rows_never_change_features_on_random_real_ticker_sample() -> None:
    """Property test on a random sample of real Phase 1 tickers: appending real + adversarial
    rows dated strictly after `t` across all input tables must never alter ANY feature at `<= t`."""
    cutoff = date(2025, 10, 10)
    as_of_hose = date(2025, 10, 2)
    as_of_hnx = date(2025, 10, 10)

    ohlcv_full = load_full_market(date(2024, 6, 1), date(2026, 12, 11))
    avail = ohlcv_full.loc[ohlcv_full["date"] <= pd.Timestamp(as_of_hose), ["ticker", "exchange"]].drop_duplicates()
    rng = np.random.default_rng(42)
    hose_pool = sorted(avail.loc[avail["exchange"] == "HOSE", "ticker"].unique())
    hnx_pool = sorted(avail.loc[avail["exchange"] == "HNX", "ticker"].unique())
    sample_hose = list(rng.choice(hose_pool, size=min(8, len(hose_pool)), replace=False))
    sample_hnx = list(rng.choice(hnx_pool, size=min(7, len(hnx_pool)), replace=False))
    sampled = sorted(set(sample_hose + sample_hnx))

    labels = pd.DataFrame(
        [
            {
                "as_of": as_of_hose,
                "exchange": "HOSE",
                "ticker": tk,
                "eligible": True,
                "newly_added_next": 0,
                "removed_next": pd.NA,
                "next_list_announce_date": date(2026, 1, 7),
                "exclusion_reason": "",
            }
            for tk in sample_hose
        ]
        + [
            {
                "as_of": as_of_hnx,
                "exchange": "HNX",
                "ticker": tk,
                "eligible": True,
                "newly_added_next": 0,
                "removed_next": pd.NA,
                "next_list_announce_date": date(2026, 1, 9),
                "exclusion_reason": "",
            }
            for tk in sample_hnx
        ]
    )

    ohlcv_sub = ohlcv_full.loc[ohlcv_full["ticker"].isin(sampled)].copy()
    events_all = pd.read_csv(DEFAULT_EVENTS_PATH, dtype=str).fillna("")
    events_sub = events_all.loc[events_all["ticker"].isin(sampled)].copy()
    fin_all = pd.read_csv(DEFAULT_FINANCIALS_PATH)
    fin_sub = fin_all.loc[fin_all["ticker"].isin(sampled)].copy()
    lists_all = load_lists()
    universe = load_universe_history()

    # Load real benchmarks
    vn = pd.read_csv(REPO_ROOT / "data" / "vn_market_ohlcv.csv.gz", parse_dates=["date"])
    bench = vn.loc[vn["ticker"].isin(["VNINDEX", "HNXINDEX", "VN30"])].copy()

    # Truncate every table strictly to <= cutoff
    ohlcv_cut = ohlcv_sub.loc[ohlcv_sub["date"] <= pd.Timestamp(cutoff)].copy()
    bench_cut = bench.loc[bench["date"] <= pd.Timestamp(cutoff)].copy()
    events_cut = events_sub.loc[pd.to_datetime(events_sub["event_date"]).dt.date <= cutoff].copy()
    fin_cut = fin_sub.loc[pd.to_datetime(fin_sub["public_date"]).dt.date <= cutoff].copy()
    lists_cut = lists_all.loc[pd.to_datetime(lists_all["announce_date"]).dt.date <= cutoff].copy()

    # Build adversarial future rows dated cutoff + 1 day across ALL 4 tables
    next_day = cutoff + timedelta(days=1)
    adv_ohlcv = pd.concat(
        [
            ohlcv_sub,
            pd.DataFrame(
                [
                    {
                        "date": pd.Timestamp(next_day),
                        "ticker": tk,
                        # Deliberately flip exchange in the future to catch .last() exchange leaks!
                        "exchange": "HNX" if tk in sample_hose else "HOSE",
                        "open": 999.0,
                        "high": 1000.0,
                        "low": 1.0,
                        "close": 500.0,
                        "adj_close": 500.0,
                        "volume": 999_999_999,
                        "value_vnd": 999_999_999_999,
                        "source": "adversarial",
                    }
                    for tk in sampled
                ]
            ),
        ],
        ignore_index=True,
    )
    adv_events = pd.concat(
        [
            events_sub,
            pd.DataFrame([_event_row(next_day.isoformat(), tk, "HOSE", "suspension") for tk in sampled]),
            pd.DataFrame([_event_row(next_day.isoformat(), tk, "HOSE", "audit_adverse") for tk in sampled]),
        ],
        ignore_index=True,
    )
    adv_fin = pd.concat(
        [
            fin_sub,
            pd.DataFrame([_fin_row(tk, "2026Q4", next_day.isoformat(), 1.0, -9999.0) for tk in sampled]),
        ],
        ignore_index=True,
    )
    adv_lists = pd.concat(
        [
            lists_all,
            pd.DataFrame([_list_row(next_day.isoformat(), "HOSE", tk, "full_list") for tk in sampled]),
            pd.DataFrame([_list_row(next_day.isoformat(), "HNX", tk, "full_list") for tk in sampled]),
        ],
        ignore_index=True,
    )

    f_cut = build_features(
        labels,
        ohlcv=ohlcv_cut,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=bench_cut,
        events=events_cut,
        financials=fin_cut,
        lists=lists_cut,
        universe_history=universe,
    )
    f_adv = build_features(
        labels,
        ohlcv=adv_ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=bench,
        events=adv_events,
        financials=adv_fin,
        lists=adv_lists,
        universe_history=universe,
    )

    assert len(f_cut) == len(sampled)
    assert list(f_cut.columns) == list(f_adv.columns)
    for col in f_cut.columns:
        if pd.api.types.is_numeric_dtype(f_cut[col]):
            np.testing.assert_allclose(
                f_cut[col].to_numpy(dtype=float),
                f_adv[col].to_numpy(dtype=float),
                rtol=0.0,
                atol=1e-12,
                equal_nan=True,
                err_msg=f"Future-row leakage detected in numeric feature '{col}'",
            )
        else:
            assert (f_cut[col].fillna("").to_numpy() == f_adv[col].fillna("").to_numpy()).all(), (
                f"Future-row leakage detected in non-numeric feature '{col}'"
            )


def test_real_data_features_parquet_and_audit_artifacts() -> None:
    """Verify the generated Task 2 artifacts (`data/marginability_features.parquet` and `audit.json`)."""
    import json
    from risk.marginability.features import DEFAULT_FEATURES_PATH
    from risk.marginability.labels import DEFAULT_AUDIT_PATH, DEFAULT_LABELS_PATH, load_labels

    assert DEFAULT_FEATURES_PATH.exists(), "Missing data/marginability_features.parquet"
    assert DEFAULT_AUDIT_PATH.exists(), "Missing data/marginability_audit.json"

    feats = pd.read_parquet(DEFAULT_FEATURES_PATH)
    labels = load_labels(DEFAULT_LABELS_PATH)
    assert list(feats.columns[:3]) == ["as_of", "exchange", "ticker"]
    assert len(feats) > 0
    assert int(feats.duplicated(subset=["as_of", "exchange", "ticker"]).sum()) == 0

    required_cols = {
        "vol_20d",
        "adtv_20d_bn_vnd",
        "amihud_20d",
        "floor_streak",
        "floor_days_60d",
        "max_drawdown_250d",
        "beta_120d",
        "close",
        "pct_nonzero_vol_20d",
        "status_warning",
        "status_control",
        "status_restriction",
        "status_suspension",
        "ev_warning_90d",
        "ev_warning_180d",
        "ev_warning_365d",
        "fin_net_income_1q_bn",
        "fin_net_income_2q_bn",
        "fin_net_income_4q_bn",
        "fin_consecutive_loss_quarters",
        "fin_revenue_yoy",
        "days_since_listing",
        "on_other_exchange_list",
        "times_on_list_8q",
    }
    assert required_cols.issubset(set(feats.columns))

    num_cols = feats.select_dtypes(include=[np.number]).columns
    for c in num_cols:
        assert not np.isinf(feats[c]).any(), f"Infinite value found in feature '{c}'"

    audit = json.loads(DEFAULT_AUDIT_PATH.read_text(encoding="utf-8"))
    feat_audit = audit["features"]
    assert feat_audit["rows_in"] == len(labels)
    assert feat_audit["rows_out"] == len(feats)
    assert feat_audit["rows_out"] + feat_audit["dropped_missing_price"] == feat_audit["rows_in"]


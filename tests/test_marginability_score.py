"""Unit, anti-leakage, reproducibility, and bundle tests for Task 4: Daily marginability scorer.

Covers:
  - Reproducibility: scoring the same `as_of` twice produces identical `p_ineligible_next` and `top_reasons`.
  - Zero look-ahead: appending future OHLCV, disclosures, financials, and margin lists dated strictly
    after `as_of` produces bit-identical scores and reasons.
  - Official-list exclusion invariant: stocks already on the official non-marginable list at `as_of`
    (via full_list or ad-hoc addition with `announce_date <= as_of`) are NEVER returned among
    `newly_added_next` scores or in `dashboard_bundle["marginability"]["scores_top"]`.
  - Stocks added to the official list strictly AFTER `as_of` remain eligible and scored at `as_of`.
  - Bundle schema `{as_of, model_version, eval_summary, scores_top, data_mode}` matches contract.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ingestion.margin_lists.store import ineligible_at, load_lists  # noqa: E402
from risk.marginability import load_marginability_config  # noqa: E402
from risk.marginability.score import (  # noqa: E402
    build_marginability_bundle_payload,
    score_today,
)
from risk.marginability.train import train_final  # noqa: E402


def _synthetic_ohlcv(
    tickers: list[tuple[str, str]],
    start: date = date(2024, 1, 2),
    n_days: int = 320,
) -> pd.DataFrame:
    bdays = pd.bdate_range(start=start, periods=n_days)
    rng = np.random.default_rng(19)
    rows = []
    for tk, ex in list(tickers) + [("VNINDEX", "HOSE"), ("HNXINDEX", "HNX")]:
        px = 20.0 if tk not in ("VNINDEX", "HNXINDEX") else 1200.0
        for dt in bdays:
            ret = float(np.clip(rng.normal(0.0002, 0.018), -0.06, 0.06))
            px = max(1.0, px * (1.0 + ret))
            vol = 120_000 if tk not in ("VNINDEX", "HNXINDEX") else 0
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


def _list_row(announce_date: str, exchange: str, ticker: str, list_type: str = "full_list") -> dict[str, str]:
    return {
        "announce_date": announce_date,
        "effective_date": announce_date,
        "exchange": exchange,
        "ticker": ticker,
        "list_type": list_type,
        "reason_code": "loss_after_tax",
        "reason_text": "test",
        "source_url": "https://example.test/list",
        "fetched_at": "2026-12-12T00:00:00Z",
        "parse_method": "xlsx",
    }


def _train_tiny_bundle(tmp_path: Path) -> dict:
    """Train a compact valid HGB bundle on synthetic features for scorer unit tests."""
    from tests.test_marginability_train import _make_synthetic_panel

    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 5),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 5),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HOSE", date(2022, 1, 5), date(2022, 4, 5), 5),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=25, seed=31)
    cfg = load_marginability_config()
    return train_final(feats, lbls, cfg, output_path=tmp_path / "test_model.joblib")


def test_score_today_reproducible_zero_lookahead_and_excludes_official_list(tmp_path: Path) -> None:
    as_of = date(2025, 1, 10)
    bundle = _train_tiny_bundle(tmp_path)
    cfg = load_marginability_config()

    tickers = [
        ("AAA", "HOSE"),  # eligible
        ("BBB", "HOSE"),  # already on HOSE full_list at as_of -> MUST be excluded
        ("CCC", "HOSE"),  # ad-hoc addition on 2025-01-08 <= as_of -> MUST be excluded
        ("DDD", "HOSE"),  # ad-hoc addition on 2025-01-13 > as_of -> MUST BE SCORED at as_of!
        ("EEE", "HNX"),   # eligible on HNX
        ("IPO", "HOSE"),  # listed < 180 days -> excluded
        ("FUE", "HOSE"),  # ETF prefix -> excluded
    ]
    ohlcv = _synthetic_ohlcv(tickers, start=date(2024, 1, 2), n_days=310)
    universe = pd.DataFrame(
        [
            {"ticker": "AAA", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "BBB", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "CCC", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "DDD", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "EEE", "exchange": "HNX", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "IPO", "exchange": "HOSE", "valid_from": "2024-10-01", "valid_to": "", "source": "test"},
            {"ticker": "FUE", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
        ]
    )
    lists = pd.DataFrame(
        [
            _list_row("2025-01-03", "HOSE", "BBB", "full_list"),
            _list_row("2025-01-08", "HOSE", "CCC", "addition"),
            _list_row("2025-01-08", "HNX", "ZZZ", "full_list"),
        ]
    )
    events = pd.DataFrame(
        [
            {
                "event_date": "2024-12-01",
                "ticker": "AAA",
                "exchange": "HOSE",
                "event_type": "loss_after_tax",
                "detail": "loss",
                "source_url": "https://example.test/e1",
                "fetched_at": "2026-12-12T00:00:00Z",
            }
        ]
    )
    financials = pd.DataFrame(
        [
            {
                "ticker": "AAA",
                "period": "2024Q3",
                "public_date": "2024-10-30",
                "revenue": 100e9,
                "net_income": -10e9,
                "net_income_parent": -10e9,
                "source_url": "https://example.test/f1",
                "fetched_at": "2026-12-12T00:00:00Z",
            }
        ]
    )

    kwargs = dict(
        model_bundle=bundle,
        ohlcv=ohlcv.loc[ohlcv["date"] <= pd.Timestamp(as_of)].copy(),
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=events,
        financials=financials,
        lists=lists,
        universe_history=universe,
        cfg=cfg,
    )

    s1 = score_today(as_of, **kwargs)
    s2 = score_today(as_of, **kwargs)

    # 1. Exact schema & exclusions
    assert list(s1.columns) == ["ticker", "exchange", "p_ineligible_next", "top_reasons"]
    scored_set = set(s1["ticker"])
    assert scored_set == {"AAA", "DDD", "EEE"}
    assert "BBB" not in scored_set  # on full_list <= as_of
    assert "CCC" not in scored_set  # ad-hoc addition <= as_of
    assert "IPO" not in scored_set  # < 180d listing age
    assert "FUE" not in scored_set  # ETF

    # 2. Exact reproducibility
    pd.testing.assert_frame_equal(s1, s2)
    assert s1["p_ineligible_next"].between(0.0, 1.0).all()
    assert s1["p_ineligible_next"].is_monotonic_decreasing
    for reasons in s1["top_reasons"]:
        assert isinstance(reasons, list) and 1 <= len(reasons) <= int(cfg["scoring"]["top_reasons_count"])
        for r in reasons:
            assert set(r.keys()) == {"feature", "contribution"}
            assert isinstance(r["feature"], str)
            assert np.isfinite(float(r["contribution"]))

    # 3. Zero look-ahead: append future OHLCV (> as_of), future events, future financials, future list addition
    future_events = pd.concat(
        [
            events,
            pd.DataFrame(
                [
                    {
                        "event_date": "2025-01-11",
                        "ticker": "AAA",
                        "exchange": "HOSE",
                        "event_type": "suspension",
                        "detail": "future suspension",
                        "source_url": "https://example.test/e2",
                        "fetched_at": "2026-12-12T00:00:00Z",
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    future_fin = pd.concat(
        [
            financials,
            pd.DataFrame(
                [
                    {
                        "ticker": "AAA",
                        "period": "2024Q4",
                        "public_date": "2025-01-25",
                        "revenue": 1e9,
                        "net_income": -500e9,
                        "net_income_parent": -500e9,
                        "source_url": "https://example.test/f2",
                        "fetched_at": "2026-12-12T00:00:00Z",
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    future_lists = pd.concat(
        [lists, pd.DataFrame([_list_row("2025-01-13", "HOSE", "DDD", "addition")])],
        ignore_index=True,
    )

    s_with_future = score_today(
        as_of,
        model_bundle=bundle,
        ohlcv=ohlcv,  # includes sessions strictly AFTER 2025-01-10
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=future_events,
        financials=future_fin,
        lists=future_lists,
        universe_history=universe,
        cfg=cfg,
    )
    pd.testing.assert_frame_equal(s1, s_with_future)


def test_bundle_payload_schema_and_no_official_list_overlap(tmp_path: Path) -> None:
    as_of = date(2025, 1, 10)
    bundle = _train_tiny_bundle(tmp_path)
    cfg = load_marginability_config()

    tickers = [("AAA", "HOSE"), ("BBB", "HOSE"), ("EEE", "HNX")]
    ohlcv = _synthetic_ohlcv(tickers, start=date(2024, 1, 2), n_days=300)
    universe = pd.DataFrame(
        [
            {"ticker": "AAA", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "BBB", "exchange": "HOSE", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
            {"ticker": "EEE", "exchange": "HNX", "valid_from": "2020-01-02", "valid_to": "", "source": "test"},
        ]
    )
    lists = pd.DataFrame([_list_row("2025-01-03", "HOSE", "BBB", "full_list")])
    eval_stub = {
        "model_version": cfg["model_version"],
        "config_hash": bundle["config_hash"],
        "primary": {
            "summary": {
                "folds_evaluated": 10,
                "folds_included": 8,
                "folds_excluded_lt_min_positives": 2,
                "review_budget_top_k": 20,
                "test_rows": 2000,
                "test_positives": 60,
                "base_rate": 0.03,
                "models": {
                    "tier_rule": {"display_name": "Tier", "macro_pr_auc": 0.04, "pooled_pr_auc": 0.03, "macro_roc_auc": 0.55, "macro_precision_at_k": 0.04, "macro_recall_at_k": 0.08, "pooled_brier_score": 0.5},
                    "published_rule": {"display_name": "Pub", "macro_pr_auc": 0.06, "pooled_pr_auc": 0.04, "macro_roc_auc": 0.54, "macro_precision_at_k": 0.05, "macro_recall_at_k": 0.12, "pooled_brier_score": 0.04},
                    "logistic_regression": {"display_name": "LR", "macro_pr_auc": 0.30, "pooled_pr_auc": 0.18, "macro_roc_auc": 0.80, "macro_precision_at_k": 0.21, "macro_recall_at_k": 0.42, "pooled_brier_score": 0.12},
                    "hist_gradient_boosting": {"display_name": "HGB", "macro_pr_auc": 0.29, "pooled_pr_auc": 0.17, "macro_roc_auc": 0.81, "macro_precision_at_k": 0.21, "macro_recall_at_k": 0.41, "pooled_brier_score": 0.028},
                },
            },
            "by_exchange": {},
        },
    }

    payload = build_marginability_bundle_payload(
        as_of=as_of,
        model_bundle=bundle,
        eval_payload=eval_stub,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=lists,
        universe_history=universe,
        cfg=cfg,
    )

    assert set(payload.keys()) == {"as_of", "model_version", "eval_summary", "scores_top", "data_mode"}
    assert payload["as_of"] == "2025-01-10"
    assert payload["model_version"] == cfg["model_version"]
    assert payload["data_mode"] == cfg["scoring"]["data_mode"]
    assert len(payload["scores_top"]) == 2
    inelig_hose = ineligible_at(lists, as_of=as_of, exchange="HOSE")
    scored_hose = {r["ticker"] for r in payload["scores_top"] if r["exchange"] == "HOSE"}
    assert scored_hose.isdisjoint(inelig_hose)
    assert "BBB" not in {r["ticker"] for r in payload["scores_top"]}


def test_real_production_bundle_has_no_ineligible_overlap_if_present() -> None:
    """When `models/marginability.joblib` and `web/public/data/dashboard_bundle.json` exist, verify zero overlap."""
    import json

    bundle_path = REPO_ROOT / "web" / "public" / "data" / "dashboard_bundle.json"
    model_path = REPO_ROOT / "models" / "marginability.joblib"
    if not bundle_path.exists() or not model_path.exists():
        pytest.skip("Production bundle or model not built yet")

    data = json.loads(bundle_path.read_text(encoding="utf-8"))
    marg = data.get("marginability")
    if marg is None:
        pytest.skip("marginability key not yet present in dashboard_bundle.json")

    as_of = date.fromisoformat(marg["as_of"])
    lists = load_lists()
    assert len(marg["scores_top"]) <= 50
    for ex in ("HOSE", "HNX"):
        official = ineligible_at(lists, as_of=as_of, exchange=ex)
        scored_ex = {r["ticker"] for r in marg["scores_top"] if r["exchange"] == ex}
        assert scored_ex.isdisjoint(official), f"Overlap on {ex} at {as_of}: {scored_ex & official}"


def test_score_today_percentile_features_identical_to_training_same_as_of(tmp_path: Path) -> None:
    """Cross-sectional percentile features (risk_score, risk_tier_ord) for a given ticker at `as_of`
    must be identical whether computed in training (`build_labels` -> `build_features`) or in `score_today`."""
    from risk.marginability.features import build_features
    from risk.marginability.labels import build_labels
    from risk.marginability.train import prepare_feature_matrix

    as_of = date(2025, 1, 6)
    next_q = date(2025, 4, 7)
    cfg = load_marginability_config()

    # Create tickers with deliberately distinct vol & ADTV profiles across eligible, already-ineligible,
    # too-recently-listed (< 180d), ETF, and another exchange (HNX) so any filtering before ranking or
    # cross-exchange pooling shifts risk_score / risk_tier_ord.
    specs = [
        # (ticker, exchange, vol_scale, volume, valid_from)
        ("H01", "HOSE", 0.012, 500_000, "2020-01-02"),   # eligible HOSE
        ("H02", "HOSE", 0.022, 180_000, "2020-01-02"),   # eligible HOSE
        ("H03", "HOSE", 0.030, 80_000, "2020-01-02"),    # eligible HOSE
        ("H04", "HOSE", 0.018, 250_000, "2020-01-02"),   # eligible HOSE
        ("IN1", "HOSE", 0.055, 5_000, "2020-01-02"),     # already ineligible HOSE (very high risk)
        ("IN2", "HOSE", 0.050, 8_000, "2020-01-02"),     # already ineligible HOSE (very high risk)
        ("IPO", "HOSE", 0.048, 12_000, "2024-11-01"),    # listed < 180d on HOSE (high risk)
        ("FUE", "HOSE", 0.005, 900_000, "2020-01-02"),   # ETF (non-common)
        ("N01", "HNX", 0.008, 2_000, "2020-01-02"),      # eligible HNX
        ("N02", "HNX", 0.015, 15_000, "2020-01-02"),     # eligible HNX
        ("N03", "HNX", 0.040, 1_000, "2020-01-02"),      # eligible HNX
        ("NI1", "HNX", 0.065, 500, "2020-01-02"),        # already ineligible HNX
    ]

    bdays = pd.bdate_range(start=date(2024, 1, 2), periods=280)
    rng = np.random.default_rng(77)
    ohlcv_rows = []
    for tk, ex, v_scale, vol, _ in specs:
        px = 20.0
        for dt in bdays:
            ret = float(np.clip(rng.normal(0.0, v_scale), -0.06, 0.06))
            px = max(1.0, px * (1.0 + ret))
            ohlcv_rows.append(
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
                    "value_vnd": int(round(px * 1000.0 * vol)),
                    "source": "synthetic",
                }
            )
    for idx_tk, idx_ex in (("VNINDEX", "HOSE"), ("HNXINDEX", "HNX")):
        px = 1200.0
        for dt in bdays:
            ret = float(np.clip(rng.normal(0.0002, 0.01), -0.04, 0.04))
            px = max(100.0, px * (1.0 + ret))
            ohlcv_rows.append(
                {
                    "date": dt,
                    "ticker": idx_tk,
                    "exchange": idx_ex,
                    "open": round(px, 2),
                    "high": round(px * 1.005, 2),
                    "low": round(px * 0.995, 2),
                    "close": round(px, 2),
                    "adj_close": round(px, 2),
                    "volume": 0,
                    "value_vnd": 0,
                    "source": "synthetic",
                }
            )
    ohlcv = pd.DataFrame(ohlcv_rows)

    universe = pd.DataFrame(
        [
            {"ticker": tk, "exchange": ex, "valid_from": vf, "valid_to": "", "source": "test"}
            for tk, ex, _, _, vf in specs
        ]
    )
    lists = pd.DataFrame(
        [
            _list_row(as_of.isoformat(), "HOSE", "IN1", "full_list"),
            _list_row(as_of.isoformat(), "HOSE", "IN2", "full_list"),
            _list_row(next_q.isoformat(), "HOSE", "IN1", "full_list"),
            _list_row(as_of.isoformat(), "HNX", "NI1", "full_list"),
            _list_row(next_q.isoformat(), "HNX", "NI1", "full_list"),
        ]
    )
    delisted = pd.DataFrame(columns=["ticker", "exchange", "delisting_date"])

    # Path 1 (Training): build_labels per exchange (each exchange's decision date has only that exchange) -> build_features
    lbl_hose = build_labels(lists, universe, delisted, as_of_dates={"HOSE": [as_of]}, cfg=cfg)
    lbl_hnx = build_labels(lists, universe, delisted, as_of_dates={"HNX": [as_of]}, cfg=cfg)
    feats_train_hose = build_features(
        lbl_hose,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=lists,
        universe_history=universe,
        cfg=cfg,
    )
    feats_train_hnx = build_features(
        lbl_hnx,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=lists,
        universe_history=universe,
        cfg=cfg,
    )
    feats_train = pd.concat([feats_train_hose, feats_train_hnx], ignore_index=True)
    X_train_all, feature_names = prepare_feature_matrix(feats_train, cfg)
    X_train_by_key = pd.concat(
        [feats_train[["exchange", "ticker"]].reset_index(drop=True), X_train_all.reset_index(drop=True)],
        axis=1,
    ).set_index(["exchange", "ticker"])

    # Sanity check that the fixture actually exhibits skew when ranked on eligible-only pooled candidates
    elig_only = pd.DataFrame(
        [
            {"as_of": as_of, "exchange": ex, "ticker": tk}
            for tk, ex, _, _, _ in specs
            if tk in {"H01", "H02", "H03", "H04", "N01", "N02", "N03"}
        ]
    )
    feats_skewed = build_features(
        elig_only,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=lists,
        universe_history=universe,
        cfg=cfg,
    ).set_index(["exchange", "ticker"])
    assert not np.allclose(
        feats_skewed.loc[("HOSE", "H01"), "risk_score"],
        X_train_by_key.loc[("HOSE", "H01"), "risk_score"],
        atol=1e-6,
    ), "Fixture must exhibit skew if ineligible/IPO tickers are dropped before build_features"

    # Path 2 (Serving): capture the exact feature matrix X passed to model.predict_proba inside score_today
    captured_X: list[pd.DataFrame] = []

    class _RecordingModel:
        def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
            if not captured_X:
                captured_X.append(X.copy())
            # Deterministic probability encoding risk_score for ranking verification
            p = np.clip(X["risk_score"].to_numpy(dtype=float) / 100.0, 0.0, 1.0)
            return np.column_stack([1.0 - p, p])

    rec_bundle = {
        "model": _RecordingModel(),
        "model_version": cfg["model_version"],
        "feature_names": feature_names,
        "feature_medians": {c: 0.0 for c in feature_names},
    }

    scored = score_today(
        as_of,
        model_bundle=rec_bundle,
        ohlcv=ohlcv,
        delisted_ohlcv=pd.DataFrame(),
        benchmark_ohlcv=pd.DataFrame(),
        events=pd.DataFrame(),
        financials=pd.DataFrame(),
        lists=lists,
        universe_history=universe,
        cfg=cfg,
    )

    expected_eligible = {"H01", "H02", "H03", "H04", "N01", "N02", "N03"}
    assert set(scored["ticker"]) == expected_eligible
    assert len(captured_X) == 1
    X_served = captured_X[0]
    assert len(X_served) == len(expected_eligible)

    # Verify exact equality of risk_score and risk_tier_ord for EVERY eligible ticker (HOSE and HNX)
    # Note: score_today sorts feats by (as_of, exchange, ticker) from build_features before predict_proba
    expected_order = sorted(
        [(ex, tk) for tk, ex, _, _, _ in specs if tk in expected_eligible],
        key=lambda item: (item[0], item[1]),
    )
    for row_idx, (ex, tk) in enumerate(expected_order):
        served_rs = float(X_served.iloc[row_idx]["risk_score"])
        train_rs = float(X_train_by_key.loc[(ex, tk), "risk_score"])
        served_tier = float(X_served.iloc[row_idx]["risk_tier_ord"])
        train_tier = float(X_train_by_key.loc[(ex, tk), "risk_tier_ord"])
        assert served_rs == pytest.approx(train_rs, abs=1e-12), f"risk_score skew for {(ex, tk)}: {served_rs} vs {train_rs}"
        assert served_tier == pytest.approx(train_tier, abs=1e-12), f"risk_tier_ord skew for {(ex, tk)}: {served_tier} vs {train_tier}"
        # Also verify the score_today output probability matches training risk_score / 100
        out_p = float(scored.loc[scored["ticker"] == tk, "p_ineligible_next"].iloc[0])
        assert out_p == pytest.approx(round(train_rs / 100.0, 6), abs=1e-6)


def test_refresh_marginability_preserves_other_dashboard_sections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import scripts.build_dashboard_data as builder

    path = tmp_path / "dashboard_bundle.json"
    original = {"meta": {"as_of_date": "2025-01-06"}, "scorecard": [{"ticker": "AAA"}], "marginability": None}
    path.write_text(json.dumps(original), encoding="utf-8")
    calls = []

    def build_payload(*, as_of):
        calls.append(as_of)
        return {"as_of": as_of, "scores_top": [], "eval_summary": {"selected_model": "logistic_regression"}}

    monkeypatch.setattr(builder, "build_marginability_bundle_payload", build_payload)
    builder.refresh_marginability_bundle(path)
    result = json.loads(path.read_text(encoding="utf-8"))
    assert calls == [original["meta"]["as_of_date"]]
    assert result["marginability"] == build_payload(as_of=calls[0])
    assert {k: v for k, v in result.items() if k != "marginability"} == {
        k: v for k, v in original.items() if k != "marginability"
    }


@pytest.mark.parametrize("cutoff", ["2025-01-13", None, "garbage"])
def test_bundle_payload_withholds_model_output_when_labels_postdate_as_of(cutoff) -> None:
    """Rebuilding an older bundle with a model trained on later label announcements is look-ahead."""
    stub = {"model_version": "test", "trained_max_next_announce_date": cutoff}
    payload = build_marginability_bundle_payload(as_of=date(2025, 1, 10), model_bundle=stub, eval_payload={})
    assert payload["scores_top"] == [] and payload["eval_summary"] == {}
    assert payload["unavailable_reason"]

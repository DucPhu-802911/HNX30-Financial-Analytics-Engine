"""Unit, label-maturity, and walk-forward tests for Task 3: Marginability trainer & baselines.

Covers:
  - Hand-verified metric calculations (PR-AUC, ROC-AUC, Precision@K, Recall@K, Brier) on a tiny known example.
  - Strict chronological walk-forward folds and `min_train_decision_dates` gate.
  - Label maturity invariant (independent review requirement): in fold `t`, a training row is usable
    ONLY if `next_list_announce_date <= t` (tested both per-exchange and across exchanges, plus a
    label-flip non-interference test).
  - Review Focus 5: folds with `< min_fold_positives` (< 3 positives) are flagged and excluded from
    macro averages while still listed per fold.
  - Baselines (tier rule D/E, published-rule proxy, logistic regression) and HistGradientBoosting
    (hyper-parameters selected strictly on the training window).
  - `train_final` artifact serialization (<= 5 MB), feature list, and config hash.
  - Validation report Section 6 rendering and idempotency.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
import sys

import joblib
import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from risk.marginability import load_marginability_config  # noqa: E402
from risk.marginability.train import (  # noqa: E402
    compute_fold_metrics,
    precision_recall_at_k,
    score_published_rule,
    score_tier_rule,
    select_matured_training_rows,
    train_final,
    update_validation_report_marginability_section,
    walk_forward,
)


def _make_synthetic_panel(
    quarter_schedule: list[tuple[str, date, date, int]],
    *,
    n_per_fold: int = 30,
    seed: int = 123,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Create a synthetic (features, labels) panel with known signal and configurable positives per fold."""
    rng = np.random.default_rng(seed)
    feat_rows: list[dict[str, object]] = []
    lbl_rows: list[dict[str, object]] = []

    for ex, as_of_d, next_d, n_pos in quarter_schedule:
        pos_idx = set(range(n_pos))
        for i in range(n_per_fold):
            tk = f"{ex[0]}{i:02d}"
            y = 1 if i in pos_idx else 0
            # Positives have higher volatility, lower ADTV, negative annual NI, more loss events
            vol = float(rng.normal(0.55 if y else 0.25, 0.08))
            adtv = float(max(0.1, rng.normal(1.2 if y else 12.0, 2.0)))
            ann_ni = float(rng.normal(-50.0 if y else 80.0, 25.0))
            risk_score = float(np.clip(rng.normal(82.0 if y else 38.0, 10.0), 0.0, 100.0))
            tier = "E" if (risk_score >= 85.0 or adtv < 2.5) else ("D" if risk_score >= 75.0 else "B")
            status_warn = 1 if (y and i % 2 == 0) else 0
            feat_rows.append(
                {
                    "as_of": as_of_d,
                    "exchange": ex,
                    "ticker": tk,
                    "vol_20d": vol,
                    "adtv_20d_bn_vnd": adtv,
                    "amihud_20d": float(max(0.0, rng.normal(0.8 if y else 0.1, 0.1))),
                    "floor_streak": 1 if (y and i == 0) else 0,
                    "floor_days_60d": int(rng.integers(2, 6)) if y else 0,
                    "max_drawdown_250d": float(rng.normal(-0.45 if y else -0.15, 0.08)),
                    "beta_120d": float(rng.normal(1.1, 0.25)),
                    "close": float(max(1.0, rng.normal(8.0 if y else 25.0, 4.0))),
                    "adj_close": float(max(1.0, rng.normal(8.0 if y else 25.0, 4.0))),
                    "vol_60d": vol,
                    "drawdown_pct": float(rng.normal(-0.35 if y else -0.10, 0.05)),
                    "days_to_liquidate": float(5.0 / max(adtv * 0.2, 0.05)),
                    "pct_nonzero_vol_20d": 0.6 if y else 0.98,
                    "days_since_last_trade": 0,
                    "risk_score": risk_score,
                    "risk_tier": tier,
                    "ev_warning_365d": status_warn,
                    "ev_audit_qualified_365d": 1 if (y and i == 0) else 0,
                    "ev_audit_disclaimer_365d": 0,
                    "ev_audit_adverse_365d": 0,
                    "ev_loss_after_tax_365d": 2 if y else 0,
                    "ev_total_365d": 2 + status_warn if y else 0,
                    "status_warning": status_warn,
                    "status_control": 0,
                    "status_restriction": 0,
                    "status_suspension": 0,
                    "status_any_distress": status_warn,
                    "fin_net_income_1q_bn": ann_ni / 4.0,
                    "fin_net_income_2q_bn": ann_ni / 2.0,
                    "fin_net_income_4q_bn": ann_ni,
                    "fin_consecutive_loss_quarters": 2.0 if y else 0.0,
                    "fin_revenue_yoy": -0.25 if y else 0.10,
                    "fin_latest_annual_net_income_bn": ann_ni,
                    "fin_quarters_available": 8,
                    "days_since_listing": 1000.0,
                    "on_other_exchange_list": 0,
                    "times_on_list_8q": 1 if (y and i % 3 == 0) else 0,
                }
            )
            lbl_rows.append(
                {
                    "as_of": as_of_d,
                    "exchange": ex,
                    "ticker": tk,
                    "eligible": True,
                    "newly_added_next": y,
                    "removed_next": pd.NA,
                    "next_list_announce_date": next_d,
                    "exclusion_reason": "",
                }
            )

    feats = pd.DataFrame(feat_rows)
    lbls = pd.DataFrame(lbl_rows)
    lbls["newly_added_next"] = lbls["newly_added_next"].astype("Int64")
    lbls["removed_next"] = lbls["removed_next"].astype("Int64")
    return feats, lbls


def test_metrics_on_tiny_known_example() -> None:
    """Verify exact PR-AUC, ROC-AUC, Precision@K, Recall@K, and Brier on a hand-computed 6-row example."""
    # Sorted descending by score: y = [1, 0, 1, 0, 0, 0]
    y_true = np.array([1, 0, 1, 0, 0, 0], dtype=int)
    y_score = np.array([0.9, 0.7, 0.6, 0.4, 0.2, 0.1], dtype=float)

    # Top-2 contains indices 0 (y=1) and 1 (y=0) -> P@2 = 0.5, R@2 = 0.5
    p2, r2 = precision_recall_at_k(y_true, y_score, k=2)
    assert p2 == pytest.approx(0.5, abs=1e-12)
    assert r2 == pytest.approx(0.5, abs=1e-12)

    # Top-3 contains indices 0, 1, 2 (2 positives) -> P@3 = 2/3, R@3 = 1.0
    p3, r3 = precision_recall_at_k(y_true, y_score, k=3)
    assert p3 == pytest.approx(2.0 / 3.0, abs=1e-12)
    assert r3 == pytest.approx(1.0, abs=1e-12)

    m = compute_fold_metrics(y_true, y_score, top_k=2)
    # AP = (1/1 + 2/3) / 2 = 5/6
    assert m["pr_auc"] == pytest.approx(5.0 / 6.0, abs=1e-12)
    # ROC-AUC: pos scores (0.9, 0.6) vs neg scores (0.7, 0.4, 0.2, 0.1) -> 7 of 8 pairs ordered -> 0.875
    assert m["roc_auc"] == pytest.approx(0.875, abs=1e-12)
    # Brier = mean([(0.9-1)^2, 0.7^2, (0.6-1)^2, 0.4^2, 0.2^2, 0.1^2]) = (0.01+0.49+0.16+0.16+0.04+0.01)/6 = 0.87/6
    assert m["brier_score"] == pytest.approx(0.87 / 6.0, abs=1e-12)
    assert m["precision_at_k"] == pytest.approx(0.5, abs=1e-12)
    assert m["recall_at_k"] == pytest.approx(0.5, abs=1e-12)

    # Tie-aware permutation invariance for binary baselines (4 items tied at 1.0, 2 positives among them)
    y_bin = np.array([1, 0, 1, 0, 0, 0], dtype=int)
    s_bin = np.array([1.0, 1.0, 1.0, 1.0, 0.0, 0.0], dtype=float)
    p_a, r_a = precision_recall_at_k(y_bin, s_bin, k=2)
    perm = np.array([3, 1, 0, 2, 5, 4])
    p_b, r_b = precision_recall_at_k(y_bin[perm], s_bin[perm], k=2)
    assert p_a == pytest.approx(0.5, abs=1e-12)
    assert r_a == pytest.approx(0.5, abs=1e-12)
    assert p_a == pytest.approx(p_b, abs=1e-12)
    assert r_a == pytest.approx(r_b, abs=1e-12)


def test_baselines_exact_rules() -> None:
    cfg = load_marginability_config()
    df = pd.DataFrame(
        [
            {
                "risk_tier": "E",
                "fin_latest_annual_net_income_bn": 10.0,
                "ev_audit_qualified_365d": 0,
                "ev_audit_disclaimer_365d": 0,
                "ev_audit_adverse_365d": 0,
                "status_warning": 0,
                "status_control": 0,
                "status_restriction": 0,
                "status_suspension": 0,
            },
            {
                "risk_tier": "D",
                "fin_latest_annual_net_income_bn": -5.0,
                "ev_audit_qualified_365d": 0,
                "ev_audit_disclaimer_365d": 0,
                "ev_audit_adverse_365d": 0,
                "status_warning": 0,
                "status_control": 0,
                "status_restriction": 0,
                "status_suspension": 0,
            },
            {
                "risk_tier": "B",
                "fin_latest_annual_net_income_bn": 20.0,
                "ev_audit_qualified_365d": 1,
                "ev_audit_disclaimer_365d": 0,
                "ev_audit_adverse_365d": 0,
                "status_warning": 0,
                "status_control": 0,
                "status_restriction": 0,
                "status_suspension": 0,
            },
            {
                "risk_tier": "A",
                "fin_latest_annual_net_income_bn": 50.0,
                "ev_audit_qualified_365d": 0,
                "ev_audit_disclaimer_365d": 0,
                "ev_audit_adverse_365d": 0,
                "status_warning": 1,
                "status_control": 0,
                "status_restriction": 0,
                "status_suspension": 0,
            },
            {
                "risk_tier": "A",
                "fin_latest_annual_net_income_bn": 50.0,
                "ev_audit_qualified_365d": 0,
                "ev_audit_disclaimer_365d": 0,
                "ev_audit_adverse_365d": 0,
                "status_warning": 0,
                "status_control": 0,
                "status_restriction": 0,
                "status_suspension": 0,
            },
        ]
    )
    assert score_tier_rule(df, cfg).tolist() == [1.0, 1.0, 0.0, 0.0, 0.0]
    assert score_published_rule(df, cfg).tolist() == [0.0, 1.0, 1.0, 1.0, 0.0]


def test_label_maturity_excludes_rows_whose_next_list_is_after_cutoff() -> None:
    """Extra review requirement: a training row is usable ONLY if next_list_announce_date <= fold cutoff t.

    Tests BOTH per-exchange and cross-exchange maturity, AND verifies that flipping labels of unmatured
    rows produces bit-identical predictions on fold `t`.
    """
    # Direct helper check (per-exchange and cross-exchange)
    panel = pd.DataFrame(
        [
            # Matured before HOSE 2022-04-05 (next_list 2022-01-08 <= 2022-04-05)
            {"as_of": date(2021, 10, 8), "exchange": "HNX", "ticker": "H01", "next_list_announce_date": date(2022, 1, 8)},
            # Cross-exchange UNMATURED for HOSE 2022-04-05: HNX 2022-01-08 next_list is 2022-04-14 > 2022-04-05!
            {"as_of": date(2022, 1, 8), "exchange": "HNX", "ticker": "H02", "next_list_announce_date": date(2022, 4, 14)},
            # Same-exchange matured for HOSE 2022-04-05: HOSE 2022-01-05 next_list == 2022-04-05 <= 2022-04-05
            {"as_of": date(2022, 1, 5), "exchange": "HOSE", "ticker": "S01", "next_list_announce_date": date(2022, 4, 5)},
            # Cross-exchange UNMATURED for HNX 2022-01-08: HOSE 2022-01-05 next_list is 2022-04-05 > 2022-01-08!
            # Same-exchange UNMATURED if cutoff were 2022-04-04 (1 day before next_list)
        ]
    )

    matured_for_hose_q2 = select_matured_training_rows(panel, cutoff_date=date(2022, 4, 5))
    assert set(matured_for_hose_q2["ticker"]) == {"H01", "S01"}
    assert "H02" not in set(matured_for_hose_q2["ticker"])

    matured_for_hnx_q1 = select_matured_training_rows(panel, cutoff_date=date(2022, 1, 8))
    assert set(matured_for_hnx_q1["ticker"]) == {"H01"}
    assert "S01" not in set(matured_for_hnx_q1["ticker"])

    # Per-exchange check: 1 day before HOSE next_list_announce_date (2022-04-04), S01 is NOT yet known
    matured_hose_only_early = select_matured_training_rows(panel, cutoff_date=date(2022, 4, 4), exchange="HOSE")
    assert matured_hose_only_early.empty

    # End-to-end walk-forward non-interference test:
    # Build 6 chronological dates where HOSE 2022-01-05 overlaps HNX 2022-01-08 (HOSE's next list is 2022-04-05 > 2022-01-08).
    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 4),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 4),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HNX", date(2021, 10, 8), date(2022, 1, 8), 4),
        # HOSE 2022-01-05 has as_of < 2022-01-08, but next_list = 2022-04-05 > 2022-01-08!
        ("HOSE", date(2022, 1, 5), date(2022, 4, 5), 5),
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 5),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=30, seed=7)
    cfg = load_marginability_config()
    cfg["validation"]["min_train_decision_dates"] = 3
    cfg["validation"]["review_budget_top_k"] = 5

    res_orig = walk_forward(feats, lbls, cfg)

    # Verify fold metadata enforces max(train next_list_announce_date) <= test as_of
    for fold in res_orig["folds"]:
        assert fold["train_max_as_of"] < fold["as_of"]
        assert fold["train_max_next_announce_date"] <= fold["as_of"]

    # Specifically check HNX 2022-01-08 fold: HOSE 2022-01-05 (next=2022-04-05) must NOT be in its training set!
    hnx_2022_fold = [f for f in res_orig["folds"] if f["exchange"] == "HNX" and f["as_of"] == "2022-01-08"][0]
    assert hnx_2022_fold["train_max_next_announce_date"] <= "2022-01-08"
    assert hnx_2022_fold["n_train"] == 4 * 30  # ONLY the 4 matured HNX folds, NOT HOSE 2022-01-05

    # Poison every label on HOSE 2022-01-05 -> HNX 2022-01-08 predictions must be bit-identical!
    lbls_poison = lbls.copy()
    mask_hose_q1 = (lbls_poison["exchange"] == "HOSE") & (lbls_poison["as_of"] == date(2022, 1, 5))
    lbls_poison.loc[mask_hose_q1, "newly_added_next"] = (1 - lbls_poison.loc[mask_hose_q1, "newly_added_next"]).astype("Int64")

    res_poison = walk_forward(feats, lbls_poison, cfg)
    preds_orig = res_orig["predictions"]
    preds_poison = res_poison["predictions"]
    sub_orig = preds_orig[(preds_orig["exchange"] == "HNX") & (preds_orig["as_of"] == date(2022, 1, 8))].sort_values("ticker")
    sub_poison = preds_poison[(preds_poison["exchange"] == "HNX") & (preds_poison["as_of"] == date(2022, 1, 8))].sort_values("ticker")
    for col in ("pred_logistic_regression", "pred_hist_gradient_boosting"):
        np.testing.assert_allclose(sub_orig[col].to_numpy(), sub_poison[col].to_numpy(), rtol=0.0, atol=0.0)


def test_walk_forward_chronology_and_review_focus_5_tiny_folds() -> None:
    """Folds are strictly chronological; folds with < 3 positives are flagged and excluded from macro averages."""
    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 5),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 5),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HNX", date(2021, 10, 8), date(2022, 1, 8), 5),
        # First test fold (4 matured train dates): 4 positives -> INCLUDED
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 4),
        # Second test fold: only 2 positives (< 3) -> FLAGGED & EXCLUDED from averages
        ("HNX", date(2022, 4, 14), date(2022, 7, 7), 2),
        # Third test fold: 0 positives (< 3) -> FLAGGED & EXCLUDED from averages
        ("HNX", date(2022, 7, 7), date(2022, 10, 10), 0),
        # Fourth test fold: 5 positives -> INCLUDED
        ("HNX", date(2022, 10, 10), date(2023, 1, 9), 5),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=30, seed=42)
    cfg = load_marginability_config()
    cfg["validation"]["min_train_decision_dates"] = 4
    cfg["validation"]["min_fold_positives"] = 3
    cfg["validation"]["review_budget_top_k"] = 5

    res = walk_forward(feats, lbls, cfg)
    folds = res["folds"]
    assert len(folds) == 4
    # Strictly chronological test folds
    fold_dates = [f["as_of"] for f in folds]
    assert fold_dates == sorted(fold_dates)
    assert fold_dates == ["2022-01-08", "2022-04-14", "2022-07-07", "2022-10-10"]

    # Review Focus 5 flags
    assert [f["excluded_from_average"] for f in folds] == [False, True, True, False]
    assert res["summary"]["folds_evaluated"] == 4
    assert res["summary"]["folds_included"] == 2
    assert res["summary"]["folds_excluded_lt_min_positives"] == 2

    # Macro averages must equal the exact mean over ONLY the 2 included folds
    inc_folds = [f for f in folds if not f["excluded_from_average"]]
    for model_name in ("tier_rule", "published_rule", "logistic_regression", "hist_gradient_boosting"):
        expected_pr = float(np.mean([f["models"][model_name]["pr_auc"] for f in inc_folds]))
        assert res["summary"]["models"][model_name]["macro_pr_auc"] == pytest.approx(expected_pr, abs=1e-6)


def test_train_final_saves_compact_bundle_and_report_section_is_idempotent(tmp_path: Path) -> None:
    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 5),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 5),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HNX", date(2021, 10, 8), date(2022, 1, 8), 5),
        ("HOSE", date(2022, 1, 5), date(2022, 4, 5), 5),
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 5),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=30, seed=99)
    cfg = load_marginability_config()
    cfg["validation"]["min_train_decision_dates"] = 3
    cfg["validation"]["review_budget_top_k"] = 5

    model_path = tmp_path / "marginability.joblib"
    bundle = train_final(feats, lbls, cfg, output_path=model_path)
    assert model_path.exists()
    size_mb = model_path.stat().st_size / (1024 * 1024)
    assert size_mb <= float(cfg["models"]["max_artifact_mb"])

    loaded = joblib.load(model_path)
    assert loaded["model_version"] == cfg["model_version"]
    assert isinstance(loaded["config_hash"], str) and len(loaded["config_hash"]) == 64
    assert isinstance(loaded["feature_names"], list) and len(loaded["feature_names"]) > 10
    assert isinstance(loaded["feature_medians"], dict)
    assert set(loaded["feature_medians"].keys()) == set(loaded["feature_names"])
    assert loaded["trained_on_rows"] == len(lbls)
    assert bundle["config_hash"] == loaded["config_hash"]

    # Report rendering + idempotency check
    wf = walk_forward(feats, lbls, cfg)
    report_path = tmp_path / "validation_report.md"
    report_path.write_text(
        "# Report\n\n## 5. Survivorship Bias Study\n\nExisting section 5.\n\n"
        "## 6. Known Limitations & Survivorship Disclosure\n\n1. Existing limitation.\n",
        encoding="utf-8",
    )
    update_validation_report_marginability_section(report_path, eval_payload={"primary": wf}, audit_payload={})
    text1 = report_path.read_text(encoding="utf-8")
    assert "## 6. Marginability vs official lists" in text1
    assert "## 7. Known Limitations & Survivorship Disclosure" in text1
    assert "Existing section 5." in text1

    # Running a second time must be idempotent (no duplicate Section 6)
    update_validation_report_marginability_section(report_path, eval_payload={"primary": wf}, audit_payload={})
    text2 = report_path.read_text(encoding="utf-8")
    assert text2 == text1
    assert text2.count("## 6. Marginability vs official lists") == 1


def test_label_maturity_same_exchange_walk_forward_and_train_final_cutoff(tmp_path: Path) -> None:
    """Same-exchange unmatured row (as_of < t but next_list_announce_date > t) must be excluded in walk_forward and train_final."""
    schedule = [
        ("HOSE", date(2021, 1, 5), date(2021, 4, 5), 4),
        ("HOSE", date(2021, 4, 5), date(2021, 7, 5), 4),
        ("HOSE", date(2021, 7, 5), date(2021, 10, 5), 4),
        ("HOSE", date(2021, 10, 5), date(2022, 1, 5), 4),
        # Delayed same-exchange transition: as_of < 2022-04-05, but next_list = 2022-07-04 > 2022-04-05!
        ("HOSE", date(2022, 1, 5), date(2022, 7, 4), 5),
        ("HOSE", date(2022, 4, 5), date(2022, 7, 4), 4),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=25, seed=17)
    cfg = load_marginability_config()
    cfg["validation"]["min_train_decision_dates"] = 3
    cfg["validation"]["review_budget_top_k"] = 5

    res_orig = walk_forward(feats, lbls, cfg)
    q2_fold = [f for f in res_orig["folds"] if f["as_of"] == "2022-04-05"][0]
    assert q2_fold["train_max_next_announce_date"] <= "2022-04-05"
    assert q2_fold["n_train"] == 4 * 25  # excludes HOSE 2022-01-05 whose next list is 2022-07-04

    # Poison labels on HOSE 2022-01-05 -> HOSE 2022-04-05 predictions must be bit-identical
    lbls_poison = lbls.copy()
    mask_unmatured = lbls_poison["as_of"] == date(2022, 1, 5)
    lbls_poison.loc[mask_unmatured, "newly_added_next"] = (
        1 - lbls_poison.loc[mask_unmatured, "newly_added_next"]
    ).astype("Int64")
    res_poison = walk_forward(feats, lbls_poison, cfg)
    p_orig = res_orig["predictions"].loc[res_orig["predictions"]["as_of"] == date(2022, 4, 5)].sort_values("ticker")
    p_pois = res_poison["predictions"].loc[res_poison["predictions"]["as_of"] == date(2022, 4, 5)].sort_values("ticker")
    for col in ("pred_logistic_regression", "pred_hist_gradient_boosting"):
        np.testing.assert_allclose(p_orig[col].to_numpy(), p_pois[col].to_numpy(), rtol=0.0, atol=0.0)

    # train_final with max_as_of_cutoff must also exclude unmatured rows
    bundle_cut = train_final(
        feats,
        lbls,
        cfg,
        output_path=tmp_path / "cut.joblib",
        max_as_of_cutoff=date(2022, 4, 5),
    )
    assert bundle_cut["trained_on_rows"] == 4 * 25
    assert bundle_cut["trained_max_next_announce_date"] <= "2022-04-05"


def test_production_eval_and_artifact_invariants_if_present() -> None:
    """When production eval JSON and model joblib exist, verify <= 5 MB and zero maturity violations."""
    import json

    eval_path = REPO_ROOT / "data" / "marginability_eval.json"
    model_path = REPO_ROOT / "models" / "marginability.joblib"
    if not eval_path.exists() or not model_path.exists():
        pytest.skip("Production eval or model not built yet")

    cfg = load_marginability_config()
    size_mb = model_path.stat().st_size / (1024 * 1024)
    assert size_mb <= float(cfg["models"]["max_artifact_mb"])

    payload = json.loads(eval_path.read_text(encoding="utf-8"))
    for task_key in ("primary", "secondary"):
        task = payload.get(task_key)
        if not task:
            continue
        for fold in task.get("folds", []):
            assert fold["train_max_as_of"] < fold["as_of"]
            assert fold["train_max_next_announce_date"] <= fold["as_of"]
            if fold["n_test_positives"] < int(cfg["validation"]["min_fold_positives"]):
                assert fold["excluded_from_average"] is True
            else:
                assert fold["excluded_from_average"] is False


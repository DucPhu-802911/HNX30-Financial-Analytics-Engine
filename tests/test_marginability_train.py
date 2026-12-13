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
    for model_name in (
        "selected_procedure", "tier_rule", "published_rule", "logistic_regression", "hist_gradient_boosting",
    ):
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


@pytest.mark.parametrize("explicit_cutoff", [False, True])
def test_production_selector_receives_only_matured_rows(
    monkeypatch: pytest.MonkeyPatch, explicit_cutoff: bool,
) -> None:
    import risk.marginability.train as train_mod

    cutoff = date(2022, 4, 5)

    class FrozenDate(date):
        @classmethod
        def today(cls):
            return cutoff

    monkeypatch.setattr(train_mod, "date", FrozenDate)
    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 5),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 5),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HOSE", date(2021, 10, 5), cutoff, 5),
        # Earlier decision, but its outcome has not matured at the cutoff.
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 5),
        # Same-day decisions must also be excluded, even with a known label.
        ("HOSE", cutoff, cutoff, 5),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=30, seed=19)
    selector = train_mod.select_model_in_training_window
    seen_rows = []

    def guard(train_df, X_train, y_train, cfg):
        assert (train_df["as_of"] < cutoff).all()
        assert (train_df["next_list_announce_date"] <= cutoff).all()
        assert X_train.index.equals(train_df.index)
        np.testing.assert_array_equal(y_train, train_df["newly_added_next"])
        seen_rows.append(len(train_df))
        return selector(train_df, X_train, y_train, cfg)

    monkeypatch.setattr(train_mod, "select_model_in_training_window", guard)
    bundle = train_final(
        feats, lbls, output_path=None,
        max_as_of_cutoff=cutoff if explicit_cutoff else None,
    )
    assert seen_rows == [4 * 30]
    assert bundle["trained_on_rows"] == seen_rows[0]
    assert bundle["trained_max_next_announce_date"] == cutoff.isoformat()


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


def test_select_winning_model_config_driven_rule_and_tie_band() -> None:
    """Config-driven model selection picks highest macro PR-AUC outside tie_band and lower Brier inside tie_band."""
    from risk.marginability.train import select_winning_model

    cfg = load_marginability_config()
    sel_cfg = cfg["models"]["selection"]
    assert sel_cfg["primary_metric"] == "macro_pr_auc"
    assert sel_cfg["tie_breaker_metric"] == "pooled_brier_score"
    assert float(sel_cfg["tie_band"]) > 0.0

    def _summary(lr_pr: float, lr_brier: float, hgb_pr: float, hgb_brier: float) -> dict[str, object]:
        return {
            "models": {
                "logistic_regression": {
                    "display_name": "Baseline (c): Logistic Regression",
                    "macro_pr_auc": lr_pr,
                    "macro_precision_at_k": 0.2177,
                    "pooled_brier_score": lr_brier,
                },
                "hist_gradient_boosting": {
                    "display_name": "Model: HistGradientBoosting",
                    "macro_pr_auc": hgb_pr,
                    "macro_precision_at_k": 0.2145,
                    "pooled_brier_score": hgb_brier,
                },
            }
        }

    # Case 1: LR beats HGB outside tie_band (0.3136 vs 0.2840, margin 0.0296 > 0.01) -> LR wins
    res1 = select_winning_model(_summary(0.3136, 0.0293, 0.2840, 0.0279), cfg)
    assert res1["selected_model"] == "logistic_regression"
    assert res1["decided_by"] == "primary_metric"
    assert res1["primary_margin"] == pytest.approx(0.0296, abs=1e-6)

    # Case 2: HGB beats LR outside tie_band -> HGB wins
    res2 = select_winning_model(_summary(0.2800, 0.0250, 0.3200, 0.0290), cfg)
    assert res2["selected_model"] == "hist_gradient_boosting"
    assert res2["decided_by"] == "primary_metric"

    # Case 3: Within tie_band (0.2900 vs 0.2840, margin 0.0060 <= 0.01) -> lower pooled Brier wins (HGB)
    res3 = select_winning_model(_summary(0.2900, 0.0310, 0.2840, 0.0279), cfg)
    assert res3["selected_model"] == "hist_gradient_boosting"
    assert res3["decided_by"] == "tie_breaker_calibration"
    assert set(res3["within_tie_band"]) == {"logistic_regression", "hist_gradient_boosting"}

    # Case 4: Within tie_band, LR better calibrated -> LR wins
    res4 = select_winning_model(_summary(0.2860, 0.0250, 0.2900, 0.0290), cfg)
    assert res4["selected_model"] == "logistic_regression"
    assert res4["decided_by"] == "tie_breaker_calibration"


def test_logistic_regression_prior_odds_calibration_and_uncalibrated_flag(tmp_path: Path) -> None:
    """Calibrated class-balanced LR fixes Brier while preserving macro PR-AUC; uncalibrated mode labels scores honestly."""
    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 3),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 3),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 3),
        ("HNX", date(2021, 10, 8), date(2022, 1, 8), 3),
        ("HOSE", date(2022, 1, 5), date(2022, 4, 5), 3),
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 3),
        ("HOSE", date(2022, 4, 5), date(2022, 7, 4), 3),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=60, seed=55)
    # Add overlapping noise across numeric features so classes are realistically non-separable (raw balanced LR has high Brier)
    rng = np.random.default_rng(101)
    y_vec = lbls["newly_added_next"].to_numpy(dtype=float)
    for col in feats.columns:
        if col in ("as_of", "exchange", "ticker", "risk_tier"):
            continue
        feats[col] = rng.normal(0.0, 1.0, size=len(feats)) + (0.6 * y_vec if col == "vol_20d" else 0.0)
    feats["risk_tier"] = np.where(feats["vol_20d"] > 0.5, "D", "B")

    cfg_cal = load_marginability_config()
    cfg_cal["validation"]["min_train_decision_dates"] = 4
    cfg_cal["validation"]["review_budget_top_k"] = 5
    cfg_cal["models"]["logistic_regression_calibration"] = {"enabled": True, "method": "prior_odds"}

    cfg_uncal = load_marginability_config()
    cfg_uncal["validation"]["min_train_decision_dates"] = 4
    cfg_uncal["validation"]["review_budget_top_k"] = 5
    cfg_uncal["models"]["logistic_regression_calibration"] = {"enabled": False, "method": "none"}

    wf_cal = walk_forward(feats, lbls, cfg_cal)
    wf_uncal = walk_forward(feats, lbls, cfg_uncal)

    lr_cal = wf_cal["summary"]["models"]["logistic_regression"]
    lr_uncal = wf_uncal["summary"]["models"]["logistic_regression"]

    # Strictly monotone per-fold calibration preserves macro PR-AUC exactly while sharply improving Brier
    assert lr_cal["macro_pr_auc"] == pytest.approx(lr_uncal["macro_pr_auc"], abs=1e-6)
    assert lr_cal["pooled_brier_score"] < lr_uncal["pooled_brier_score"]
    assert abs(lr_cal["mean_pred_prob"] - wf_cal["summary"]["base_rate"]) < abs(
        lr_uncal["mean_pred_prob"] - wf_uncal["summary"]["base_rate"]
    )

    # Final calibrated LR bundle round-trips via joblib and carries explicit calibration metadata
    b_cal = train_final(feats, lbls, cfg_cal, output_path=tmp_path / "lr_cal.joblib", model_type="logistic_regression")
    loaded_cal = joblib.load(tmp_path / "lr_cal.joblib")
    assert loaded_cal["model_type"] == "logistic_regression"
    assert loaded_cal["probability_calibrated"] is True
    assert loaded_cal["calibration_method"] == "prior_odds"
    assert loaded_cal["score_semantics"] == "calibrated_probability"
    assert b_cal["model_type"] == "logistic_regression"

    # Uncalibrated LR explicitly labels its outputs as uncalibrated scores
    b_uncal = train_final(feats, lbls, cfg_uncal, output_path=tmp_path / "lr_uncal.joblib", model_type="logistic_regression")
    assert b_uncal["model_type"] == "logistic_regression"
    assert b_uncal["probability_calibrated"] is False
    assert b_uncal["score_semantics"] == "uncalibrated_score"


def test_run_training_pipeline_ships_selected_winner_and_renders_selection_paragraph(tmp_path: Path) -> None:
    """run_training_pipeline applies the config selection rule, ships the winner, and documents it in Section 6."""
    import json
    from risk.marginability.labels import save_labels
    from risk.marginability.train import run_training_pipeline

    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 5),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 5),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HNX", date(2021, 10, 8), date(2022, 1, 8), 5),
        ("HOSE", date(2022, 1, 5), date(2022, 4, 5), 5),
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 5),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=30, seed=99)

    feats_path = tmp_path / "features.parquet"
    labels_path = tmp_path / "labels.csv"
    audit_path = tmp_path / "audit.json"
    model_path = tmp_path / "marginability.joblib"
    eval_path = tmp_path / "eval.json"
    report_path = tmp_path / "validation_report.md"

    feats.to_parquet(feats_path, index=False)
    save_labels(lbls, labels_path)
    audit_path.write_text(json.dumps({}), encoding="utf-8")
    report_path.write_text("# Report\n\n## 6. Known Limitations & Survivorship Disclosure\n\n1. Caveat.\n", encoding="utf-8")

    eval_payload, bundle = run_training_pipeline(
        features_path=feats_path,
        labels_path=labels_path,
        audit_path=audit_path,
        model_output_path=model_path,
        eval_output_path=eval_path,
        report_path=report_path,
    )

    assert "model_selection" in eval_payload
    winner = eval_payload["model_selection"]["selected_model"]
    assert winner in ("logistic_regression", "hist_gradient_boosting")
    assert bundle["model_type"] == winner
    assert eval_payload["model_artifact"]["model_type"] == winner

    report_text = report_path.read_text(encoding="utf-8")
    assert "### Model Selection" in report_text
    assert "macro_pr_auc" in report_text or "Macro PR-AUC" in report_text
    assert winner in report_text or eval_payload["model_selection"]["selected_display_name"] in report_text


def test_nested_selection_never_receives_outer_test_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nested family selection must run inside each outer fold's matured training window and never see outer test rows."""
    import risk.marginability.train as train_mod

    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 4),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 4),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HNX", date(2021, 10, 8), date(2022, 1, 8), 4),
        ("HOSE", date(2022, 1, 5), date(2022, 4, 5), 5),
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 5),
        ("HOSE", date(2022, 4, 5), date(2022, 7, 4), 4),
        ("HNX", date(2022, 4, 14), date(2022, 7, 7), 4),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=30, seed=11)
    cfg = load_marginability_config()
    cfg["validation"]["min_train_decision_dates"] = 4
    cfg["validation"]["review_budget_top_k"] = 5

    orig_selector = train_mod.select_model_in_training_window
    seen_train_frames: list[pd.DataFrame] = []

    def _spy_selector(
        train_df: pd.DataFrame,
        X_train: pd.DataFrame,
        y_train: np.ndarray,
        sel_cfg=None,
    ) -> dict[str, object]:
        assert X_train.index.equals(train_df.index)
        np.testing.assert_array_equal(y_train, train_df["newly_added_next"])
        seen_train_frames.append(train_df[["as_of", "exchange", "ticker", "next_list_announce_date"]].copy())
        return orig_selector(train_df, X_train, y_train, sel_cfg)

    monkeypatch.setattr(train_mod, "select_model_in_training_window", _spy_selector)
    res = walk_forward(feats, lbls, cfg)

    folds = res["folds"]
    assert len(folds) == 3
    assert len(seen_train_frames) == len(folds)

    preds = res["predictions"]
    for fold, tr_seen in zip(folds, seen_train_frames):
        test_as_of = date.fromisoformat(fold["as_of"])
        seen_as_of = set(tr_seen["as_of"])
        seen_next = set(tr_seen["next_list_announce_date"])
        # Outer test fold date must NEVER appear in the data passed to selection
        assert test_as_of not in seen_as_of
        assert all(d < test_as_of for d in seen_as_of)
        assert all(nd <= test_as_of for nd in seen_next)

        fam = fold["selected_family"]
        assert fam in ("logistic_regression", "hist_gradient_boosting")
        sub = preds[(preds["as_of"] == test_as_of) & (preds["exchange"] == fold["exchange"])]
        np.testing.assert_allclose(
            sub["pred_selected_procedure"].to_numpy(),
            sub[f"pred_{fam}"].to_numpy(),
            rtol=0.0,
            atol=0.0,
        )

    assert "selected_procedure" in res["summary"]["models"]
    counts = res["summary"]["selected_family_counts"]
    assert sum(counts.values()) == res["summary"]["folds_evaluated"]
    inc_counts = res["summary"]["selected_family_counts_included"]
    assert sum(inc_counts.values()) == res["summary"]["folds_included"]

    # Non-interference: flipping outer test labels on the last fold must not alter its selected family or predictions
    lbls_flip = lbls.copy()
    last_mask = (lbls_flip["exchange"] == "HOSE") & (lbls_flip["as_of"] == date(2022, 4, 5))
    lbls_flip.loc[last_mask, "newly_added_next"] = (1 - lbls_flip.loc[last_mask, "newly_added_next"]).astype("Int64")
    monkeypatch.setattr(train_mod, "select_model_in_training_window", orig_selector)
    res_flip = walk_forward(feats, lbls_flip, cfg)
    last_orig = [f for f in folds if f["as_of"] == "2022-04-05"][0]
    last_flip = [f for f in res_flip["folds"] if f["as_of"] == "2022-04-05"][0]
    assert last_orig["selected_family"] == last_flip["selected_family"]
    assert last_orig["selected_hgb_params"] == last_flip["selected_hgb_params"]
    orig_preds = preds.loc[preds["as_of"] == date(2022, 4, 5), "pred_selected_procedure"]
    flip_preds = res_flip["predictions"].loc[
        res_flip["predictions"]["as_of"] == date(2022, 4, 5), "pred_selected_procedure"
    ]
    np.testing.assert_array_equal(orig_preds.to_numpy(), flip_preds.to_numpy())


def test_production_selection_uses_latest_matured_training_window_not_outer_test_metrics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_training_pipeline must pick the production artifact family from the latest matured training window, never outer test metrics."""
    import json
    import risk.marginability.train as train_mod
    from risk.marginability.labels import save_labels

    schedule = [
        ("HNX", date(2021, 1, 8), date(2021, 4, 8), 5),
        ("HNX", date(2021, 4, 8), date(2021, 7, 8), 5),
        ("HNX", date(2021, 7, 8), date(2021, 10, 8), 5),
        ("HNX", date(2021, 10, 8), date(2022, 1, 8), 5),
        ("HOSE", date(2022, 1, 5), date(2022, 4, 5), 5),
        ("HNX", date(2022, 1, 8), date(2022, 4, 14), 5),
    ]
    feats, lbls = _make_synthetic_panel(schedule, n_per_fold=30, seed=99)

    feats_path = tmp_path / "features.parquet"
    labels_path = tmp_path / "labels.csv"
    audit_path = tmp_path / "audit.json"
    model_path = tmp_path / "marginability.joblib"
    eval_path = tmp_path / "eval.json"
    report_path = tmp_path / "validation_report.md"

    feats.to_parquet(feats_path, index=False)
    save_labels(lbls, labels_path)
    audit_path.write_text(json.dumps({}), encoding="utf-8")
    report_path.write_text("# Report\n\n## 6. Known Limitations & Survivorship Disclosure\n\n1. Caveat.\n", encoding="utf-8")

    # Guard: select_winning_model must never be called with outer-test summary (which includes tier_rule/selected_procedure)
    orig_swm = train_mod.select_winning_model

    def _guard_swm(summary, sel_cfg=None):
        models_keys = set((summary.get("models") or {}).keys())
        assert "tier_rule" not in models_keys, "select_winning_model must not be called on outer test-fold summary"
        assert "selected_procedure" not in models_keys, "select_winning_model must not be called on outer test-fold summary"
        return orig_swm(summary, sel_cfg)

    monkeypatch.setattr(train_mod, "select_winning_model", _guard_swm)

    eval_payload, bundle = train_mod.run_training_pipeline(
        features_path=feats_path,
        labels_path=labels_path,
        audit_path=audit_path,
        model_output_path=model_path,
        eval_output_path=eval_path,
        report_path=report_path,
    )

    sel = eval_payload["model_selection"]
    assert sel["selection_scope"] == "nested_training_window"
    assert sel["inner_split"]["available"] is True
    assert sel["inner_split"]["outer_train_as_of_max"] == bundle["trained_as_of_max"]
    assert sel["inner_split"]["inner_train_max_next_announce_date"] <= sel["inner_split"]["inner_cutoff"]
    assert bundle["model_type"] == sel["selected_model"]
    assert eval_payload["model_artifact"]["model_type"] == sel["selected_model"]

    # Section 6 must lead with selected-procedure row and report per-fold picked family
    report_text = report_path.read_text(encoding="utf-8")
    table_header = "| Model / Baseline | Macro PR-AUC |"
    idx_header = report_text.index(table_header)
    after_header = report_text[idx_header:].splitlines()
    first_data_row = after_header[2]
    assert "Selected Procedure" in first_data_row
    assert "| Picked |" in report_text


def test_shipped_model_eval_and_dashboard_agree_on_selection() -> None:
    import json
    from risk.marginability.train import compute_config_hash, select_winning_model

    cfg = load_marginability_config()
    payload = json.loads((REPO_ROOT / "data/marginability_eval.json").read_text(encoding="utf-8"))
    bundle = joblib.load(REPO_ROOT / "models/marginability.joblib")
    dashboard = json.loads((REPO_ROOT / "web/public/data/dashboard_bundle.json").read_text(encoding="utf-8"))
    sel = payload["model_selection"]
    assert sel["selection_scope"] == "nested_training_window"
    assert sel["inner_split"]["available"] is True
    assert sel["inner_split"]["inner_train_max_as_of"] < sel["inner_split"]["inner_cutoff"]
    assert sel["inner_split"]["inner_train_max_next_announce_date"] <= sel["inner_split"]["inner_cutoff"]
    assert sel["inner_split"]["outer_train_as_of_max"] == bundle["trained_as_of_max"]
    recomputed = select_winning_model({"models": sel["candidate_metrics"]}, cfg)
    assert sel["selected_model"] == recomputed["selected_model"]
    assert sel["decided_by"] == recomputed["decided_by"]
    assert bundle["model_type"] == sel["selected_model"]
    assert "selected_procedure" in payload["primary"]["summary"]["models"]
    counts = payload["primary"]["summary"]["selected_family_counts"]
    assert sum(counts.values()) == payload["primary"]["summary"]["folds_evaluated"]
    summary = dashboard["marginability"]["eval_summary"]
    assert summary["selected_model"] == bundle["model_type"]
    assert summary["models"][0]["model"] == "selected_procedure"
    for key in ("config_hash", "probability_calibrated", "calibration_method", "score_semantics"):
        assert summary[key] == payload["model_artifact"][key] == bundle[key]
    assert bundle["config_hash"] == compute_config_hash(cfg)
    assert bundle["trained_max_next_announce_date"] <= dashboard["marginability"]["as_of"]
    if bundle["model_type"] == "logistic_regression":
        assert bundle["probability_calibrated"] or bundle["score_semantics"] == "uncalibrated_score"

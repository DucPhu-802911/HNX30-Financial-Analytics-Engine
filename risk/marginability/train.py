"""Walk-forward training, baselines, calibration, and reporting for the Phase 2 marginability model.

Strict invariants:
  - Chronological walk-forward by official list announce date `(as_of, exchange)` — never random splits.
  - Strict label maturity: for fold cutoff `t = as_of`, a training row is usable ONLY if
    `row.as_of < t` AND `row.next_list_announce_date <= t` (checked across all exchanges and
    per exchange; zero future-label leakage).
  - Model family selection (`logistic_regression` vs `hist_gradient_boosting`) and
    `HistGradientBoostingClassifier` hyper-parameter selection both run strictly inside each
    outer fold's matured training window using a nested chronological split; the production
    artifact family is selected by the same rule on the latest matured training window, never
    on outer walk-forward test folds.
  - Folds with `< min_fold_positives` (< 3 positives) are flagged and excluded from macro averages
    while remaining visible in per-quarter tables (Review Focus 5).
  - All thresholds, windows, baselines, and hyper-parameters are loaded from `config/marginability_model.yml`.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from risk.marginability import load_marginability_config  # noqa: E402
from risk.marginability.features import DEFAULT_FEATURES_PATH  # noqa: E402
from risk.marginability.labels import (  # noqa: E402
    DEFAULT_AUDIT_PATH,
    DEFAULT_LABELS_PATH,
    _quarter_label,
    load_labels,
)

DEFAULT_MODEL_PATH = _REPO_ROOT / "models" / "marginability.joblib"
DEFAULT_EVAL_PATH = _REPO_ROOT / "data" / "marginability_eval.json"
DEFAULT_VALIDATION_REPORT_PATH = _REPO_ROOT / "docs" / "validation_report.md"

SELECTED_PROCEDURE_MODEL = "selected_procedure"

MODEL_NAMES: tuple[str, ...] = (
    SELECTED_PROCEDURE_MODEL,
    "tier_rule",
    "published_rule",
    "logistic_regression",
    "hist_gradient_boosting",
)

MODEL_DISPLAY_NAMES: dict[str, str] = {
    SELECTED_PROCEDURE_MODEL: "Selected Procedure (Nested LR/HGB)",
    "tier_rule": "Baseline (a): Current Tier Rule (D/E)",
    "published_rule": "Baseline (b): Published-Rule Proxy",
    "logistic_regression": "Baseline (c): Logistic Regression (Fixed)",
    "hist_gradient_boosting": "Model: HistGradientBoosting (Fixed)",
}

_NON_FEATURE_COLS: frozenset[str] = frozenset(
    {
        "as_of",
        "exchange",
        "ticker",
        "risk_tier",
        "eligible",
        "newly_added_next",
        "removed_next",
        "next_list_announce_date",
        "exclusion_reason",
    }
)


def _to_date(value: Any) -> date | None:
    if value is None or pd.isna(value):
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s or s.lower() == "nan":
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        ts = pd.to_datetime(s, errors="coerce")
        return None if pd.isna(ts) else ts.date()


def compute_config_hash(cfg: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 hash of canonical JSON representation of config."""
    canonical = json.dumps(cfg, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def select_matured_training_rows(
    df: pd.DataFrame,
    cutoff_date: date,
    *,
    exchange: str | None = None,
) -> pd.DataFrame:
    """Return strictly matured training rows whose label was already KNOWN at `cutoff_date`.

    Enforces BOTH:
      1. `as_of < cutoff_date` (decision strictly precedes fold cutoff)
      2. `next_list_announce_date <= cutoff_date` (outcome list already announced at or before cutoff)
    """
    if df is None or df.empty:
        return df.iloc[0:0].copy() if df is not None else pd.DataFrame()

    cutoff = _to_date(cutoff_date)
    if cutoff is None:
        raise ValueError(f"Invalid cutoff_date: {cutoff_date!r}")

    as_of_s = df["as_of"].map(_to_date)
    next_s = df["next_list_announce_date"].map(_to_date)

    mask = as_of_s.notna() & next_s.notna() & (as_of_s < cutoff) & (next_s <= cutoff)
    if exchange is not None:
        ex_u = str(exchange).strip().upper()
        mask &= df["exchange"].astype(str).str.strip().str.upper() == ex_u
    return df.loc[mask].copy()


def prepare_feature_matrix(
    df: pd.DataFrame,
    cfg: Mapping[str, Any],
    *,
    feature_names: Sequence[str] | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Build numeric ML feature matrix from raw feature frame with deterministic columns."""
    base_cfg = cfg.get("baselines") or {}
    tier_ord_raw = base_cfg.get("risk_tier_ordinal") or {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4}
    tier_ord = {str(k).strip().upper(): float(v) for k, v in tier_ord_raw.items()}

    work = pd.DataFrame(index=df.index)
    if "exchange" in df.columns:
        work["exchange_is_hose"] = (
            df["exchange"].astype(str).str.strip().str.upper() == "HOSE"
        ).astype(float)
    else:
        work["exchange_is_hose"] = 0.0

    if "risk_tier" in df.columns:
        work["risk_tier_ord"] = (
            df["risk_tier"].astype(str).str.strip().str.upper().map(tier_ord).astype(float)
        )
    else:
        work["risk_tier_ord"] = np.nan

    if feature_names is not None:
        cols = list(feature_names)
        for col in cols:
            if col in work.columns:
                continue
            if col in df.columns:
                work[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
            else:
                work[col] = np.nan
        X = work[cols].replace([np.inf, -np.inf], np.nan)
        return X, cols

    numeric_cols: list[str] = []
    for col in df.columns:
        if col in _NON_FEATURE_COLS or col in work.columns:
            continue
        series = pd.to_numeric(df[col], errors="coerce")
        # Include column if it is numeric or coercible without wiping out non-null string data
        if pd.api.types.is_numeric_dtype(df[col]) or series.notna().any():
            work[col] = series.astype(float)
            numeric_cols.append(col)

    ordered_cols = ["exchange_is_hose", "risk_tier_ord"] + numeric_cols
    X = work[ordered_cols].replace([np.inf, -np.inf], np.nan)
    return X, ordered_cols


def score_tier_rule(df: pd.DataFrame, cfg: Mapping[str, Any], *, invert: bool = False) -> np.ndarray:
    """Baseline (a): current scorecard tier rule (tier D or E -> 1.0, else 0.0)."""
    base_cfg = cfg.get("baselines") or {}
    inelig_tiers = {
        str(t).strip().upper()
        for t in (base_cfg.get("tier_rule_ineligible_tiers") or ("D", "E"))
    }
    if "risk_tier" not in df.columns:
        scores = np.zeros(len(df), dtype=float)
    else:
        tiers = df["risk_tier"].fillna("").astype(str).str.strip().str.upper()
        scores = tiers.isin(inelig_tiers).astype(float).to_numpy()
    return (1.0 - scores) if invert else scores


def score_published_rule(df: pd.DataFrame, cfg: Mapping[str, Any], *, invert: bool = False) -> np.ndarray:
    """Baseline (b): published-rule proxy (annual loss OR audit qualification OR distress status -> 1.0)."""
    base_cfg = cfg.get("baselines") or {}
    pub_cfg = base_cfg.get("published_rule") or {}
    ann_col = str(pub_cfg.get("annual_net_income_col", "fin_latest_annual_net_income_bn"))
    audit_cols = [
        str(c)
        for c in (
            pub_cfg.get("audit_event_cols")
            or ("ev_audit_qualified_365d", "ev_audit_disclaimer_365d", "ev_audit_adverse_365d")
        )
    ]
    status_cols = [
        str(c)
        for c in (
            pub_cfg.get("status_cols")
            or ("status_warning", "status_control", "status_restriction", "status_suspension")
        )
    ]

    flag = np.zeros(len(df), dtype=bool)
    if ann_col in df.columns:
        ann_vals = pd.to_numeric(df[ann_col], errors="coerce").to_numpy(dtype=float)
        flag |= np.isfinite(ann_vals) & (ann_vals < 0.0)
    for col in audit_cols:
        if col in df.columns:
            vals = pd.to_numeric(df[col], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            flag |= vals > 0.0
    for col in status_cols:
        if col in df.columns:
            vals = pd.to_numeric(df[col], errors="coerce").fillna(0.0).to_numpy(dtype=float)
            flag |= vals > 0.0

    scores = flag.astype(float)
    return (1.0 - scores) if invert else scores


def precision_recall_at_k(
    y_true: np.ndarray | Sequence[int],
    y_score: np.ndarray | Sequence[float],
    k: int,
) -> tuple[float, float | None]:
    """Compute tie-aware Precision@K and Recall@K.

    For continuous distinct scores this equals exact top-K precision and recall.
    When multiple items tie at the K-th score cutoff (e.g. binary baselines), computes exact
    permutation-invariant expected hits under uniform tie-breaking at the boundary.
    """
    y = np.asarray(y_true, dtype=int)
    s = np.asarray(y_score, dtype=float)
    n = len(y)
    if n == 0 or k <= 0:
        return 0.0, None
    k_eff = min(int(k), n)
    # Replace NaNs with -inf so they rank last
    s_clean = np.where(np.isfinite(s), s, -np.inf)

    order = np.argsort(-s_clean, kind="mergesort")
    s_sorted = s_clean[order]
    threshold = s_sorted[k_eff - 1]

    above_mask = s_clean > threshold
    tied_mask = s_clean == threshold
    n_above = int(above_mask.sum())
    pos_above = float(y[above_mask].sum())

    rem = k_eff - n_above
    n_tied = int(tied_mask.sum())
    pos_tied = float(y[tied_mask].sum())

    expected_hits = pos_above + (rem * (pos_tied / n_tied) if (rem > 0 and n_tied > 0) else 0.0)
    precision = expected_hits / float(k_eff)
    total_pos = int(y.sum())
    recall = (expected_hits / float(total_pos)) if total_pos > 0 else None
    return float(precision), (float(recall) if recall is not None else None)


def compute_fold_metrics(
    y_true: np.ndarray | Sequence[int],
    y_score: np.ndarray | Sequence[float],
    *,
    top_k: int,
) -> dict[str, float | int | None]:
    """Compute PR-AUC, ROC-AUC, Precision@K, Recall@K, Brier score, and mean predicted probability."""
    y = np.asarray(y_true, dtype=int)
    s = np.clip(np.asarray(y_score, dtype=float), 0.0, 1.0)
    n = len(y)
    n_pos = int(y.sum())
    k_used = min(int(top_k), n) if n > 0 else 0

    prec_k, rec_k = precision_recall_at_k(y, s, k_used)
    pr_auc = float(average_precision_score(y, s)) if (0 < n_pos < n) else None
    roc_auc = float(roc_auc_score(y, s)) if (0 < n_pos < n) else None
    brier = float(brier_score_loss(y, s)) if n > 0 else None
    mean_p = float(np.mean(s)) if n > 0 else None

    return {
        "pr_auc": pr_auc,
        "roc_auc": roc_auc,
        "precision_at_k": prec_k,
        "recall_at_k": rec_k,
        "brier_score": brier,
        "mean_pred_prob": mean_p,
        "k_used": int(k_used),
    }


def compute_calibration_bins(
    y_true: np.ndarray | Sequence[int],
    y_score: np.ndarray | Sequence[float],
    *,
    n_bins: int = 5,
) -> list[dict[str, Any]]:
    """Compute quantile/equal-frequency calibration bins on pooled test predictions."""
    y = np.asarray(y_true, dtype=int)
    s = np.clip(np.asarray(y_score, dtype=float), 0.0, 1.0)
    if len(y) == 0:
        return []

    df_cal = pd.DataFrame({"y": y, "p": s})
    try:
        df_cal["bin"] = pd.qcut(df_cal["p"], q=n_bins, duplicates="drop")
    except ValueError:
        df_cal["bin"] = pd.cut(df_cal["p"], bins=min(n_bins, max(1, len(np.unique(s)))), include_lowest=True)

    bins_out: list[dict[str, Any]] = []
    for idx, (interval, grp) in enumerate(df_cal.groupby("bin", observed=True), start=1):
        bins_out.append(
            {
                "bin": idx,
                "p_min": round(float(grp["p"].min()), 6),
                "p_max": round(float(grp["p"].max()), 6),
                "count": int(len(grp)),
                "positives": int(grp["y"].sum()),
                "mean_predicted_prob": round(float(grp["p"].mean()), 6),
                "observed_rate": round(float(grp["y"].mean()), 6),
            }
        )
    return bins_out


class PriorCalibratedClassifier:
    """Strictly causal Bayes prior-odds calibrator for class-balanced binary classifiers.

    Subtracts `log((1 - pi) / pi)` using only the training prevalence `pi`.
    This assumes weighting changes only prior odds; regularization and model
    misspecification can leave residual calibration error on unseen data.
    """

    def __init__(self, estimator: Any, *, method: str = "prior_odds") -> None:
        self.estimator = estimator
        self.method = str(method).strip().lower()
        self.prior_rate_: float = 0.5
        self.logit_offset_: float = 0.0
        self.classes_: np.ndarray = np.array([0, 1], dtype=int)

    def fit(self, X: pd.DataFrame | np.ndarray, y: np.ndarray | Sequence[int]) -> "PriorCalibratedClassifier":
        y_arr = np.asarray(y, dtype=int)
        self.estimator.fit(X, y_arr)
        pi = float(np.clip(np.mean(y_arr), 1e-6, 1.0 - 1e-6)) if len(y_arr) > 0 else 0.5
        self.prior_rate_ = pi
        if self.method == "prior_odds":
            self.logit_offset_ = float(np.log((1.0 - pi) / pi))
        else:
            self.logit_offset_ = 0.0
        self.classes_ = np.array([0, 1], dtype=int)
        return self

    def predict_proba(self, X: pd.DataFrame | np.ndarray) -> np.ndarray:
        if hasattr(self.estimator, "decision_function"):
            z = np.asarray(self.estimator.decision_function(X), dtype=float)
        else:
            p_raw = np.clip(self.estimator.predict_proba(X)[:, 1].astype(float), 1e-12, 1.0 - 1e-12)
            z = np.log(p_raw / (1.0 - p_raw))
        z_cal = np.clip(z - self.logit_offset_, -500.0, 500.0)
        p1 = 1.0 / (1.0 + np.exp(-z_cal))
        return np.column_stack([1.0 - p1, p1])


def _build_lr_pipeline(cfg: Mapping[str, Any]) -> Pipeline:
    models_cfg = cfg.get("models") or {}
    lr_cfg = dict(models_cfg.get("logistic_regression") or {})
    val_cfg = cfg.get("validation") or {}
    lr_cfg.setdefault("random_state", int(val_cfg.get("random_state", 42)))
    # sklearn >= 1.10 deprecated C in favor of alpha = 1 / C
    sig_params = inspect.signature(LogisticRegression.__init__).parameters
    if "alpha" in sig_params and "C" in lr_cfg and "alpha" not in lr_cfg:
        c_val = float(lr_cfg.pop("C"))
        lr_cfg["alpha"] = 1.0 / c_val
    return Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
            ("clf", LogisticRegression(**lr_cfg)),
        ]
    )


def _build_lr_estimator(cfg: Mapping[str, Any]) -> tuple[Any, bool, str]:
    """Build Logistic Regression estimator plus `(probability_calibrated, calibration_method)` flags."""
    models_cfg = cfg.get("models") or {}
    lr_cfg = models_cfg.get("logistic_regression") or {}
    cal_cfg = models_cfg.get("logistic_regression_calibration") or {}
    cal_enabled = bool(cal_cfg.get("enabled", False))
    cal_method = str(cal_cfg.get("method", "none")).strip().lower()
    class_weight = lr_cfg.get("class_weight")

    pipe = _build_lr_pipeline(cfg)
    if cal_enabled and cal_method == "prior_odds":
        if str(class_weight).strip().lower() == "balanced":
            return PriorCalibratedClassifier(pipe, method="prior_odds"), True, "prior_odds"
        # Unweighted LR already models empirical log-odds natively
        return pipe, True, "native_log_loss"
    if str(class_weight).strip().lower() != "balanced":
        return pipe, True, "native_log_loss"
    return pipe, False, "none"


def select_winning_model(
    summary: Mapping[str, Any],
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply the config-driven model selection rule to candidate validation metrics.

    Rule (`config/marginability_model.yml` -> `models.selection`):
      1. Compare configured candidate models on `primary_metric` (default `macro_pr_auc`, higher is better).
      2. Candidates within `tie_band` of the best `primary_metric` are treated as tied on ranking.
      3. Among tied candidates, pick the best-calibrated model by `tie_breaker_metric`
         (default `pooled_brier_score`, lower is better).
    """
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    sel_cfg = (model_cfg.get("models") or {}).get("selection") or {}

    candidates = [
        str(c).strip()
        for c in (sel_cfg.get("candidates") or ("logistic_regression", "hist_gradient_boosting"))
    ]
    primary_metric = str(sel_cfg.get("primary_metric", "macro_pr_auc"))
    primary_higher = bool(sel_cfg.get("primary_higher_is_better", True))
    tie_band = float(sel_cfg.get("tie_band", 0.01))
    tie_metric = str(sel_cfg.get("tie_breaker_metric", "pooled_brier_score"))
    tie_lower = bool(sel_cfg.get("tie_breaker_lower_is_better", True))

    models_map = summary.get("models") or {}
    valid: list[tuple[str, float, float | None]] = []
    for c in candidates:
        ms = models_map.get(c)
        if not isinstance(ms, Mapping):
            continue
        p_val = ms.get(primary_metric)
        if p_val is None or not np.isfinite(float(p_val)):
            continue
        t_val_raw = ms.get(tie_metric)
        t_val = float(t_val_raw) if (t_val_raw is not None and np.isfinite(float(t_val_raw))) else None
        valid.append((c, float(p_val), t_val))

    if not valid:
        raise ValueError(f"No valid candidate models with finite {primary_metric!r} in evaluation summary")

    ordered_primary = sorted(
        valid,
        key=lambda item: (-item[1] if primary_higher else item[1], candidates.index(item[0])),
    )
    best_primary = ordered_primary[0][1]
    within_tie = [
        item
        for item in ordered_primary
        if ((best_primary - item[1]) if primary_higher else (item[1] - best_primary)) <= tie_band + 1e-12
    ]

    if len(within_tie) == 1:
        winner = within_tie[0][0]
        decided_by = "primary_metric"
    else:
        def _tie_key(item: tuple[str, float, float | None]) -> tuple[float, float, int]:
            c_name, p_val, t_val = item
            if t_val is None:
                t_score = float("inf")
            else:
                t_score = t_val if tie_lower else -t_val
            p_score = -p_val if primary_higher else p_val
            return (t_score, p_score, candidates.index(c_name))

        winner = min(within_tie, key=_tie_key)[0]
        decided_by = "tie_breaker_calibration"

    primary_margin = (
        round(abs(ordered_primary[0][1] - ordered_primary[1][1]), 6)
        if len(ordered_primary) >= 2
        else None
    )

    candidate_metrics: dict[str, dict[str, Any]] = {}
    for c in candidates:
        ms = models_map.get(c)
        if isinstance(ms, Mapping):
            candidate_metrics[c] = {
                "display_name": ms.get("display_name", MODEL_DISPLAY_NAMES.get(c, c)),
                "macro_pr_auc": ms.get("macro_pr_auc"),
                "macro_precision_at_k": ms.get("macro_precision_at_k"),
                "pooled_brier_score": ms.get("pooled_brier_score"),
            }

    return {
        "selected_model": winner,
        "selected_display_name": MODEL_DISPLAY_NAMES.get(winner, winner),
        "decided_by": decided_by,
        "primary_metric": primary_metric,
        "primary_higher_is_better": primary_higher,
        "tie_band": tie_band,
        "tie_breaker_metric": tie_metric,
        "tie_breaker_lower_is_better": tie_lower,
        "candidates": candidates,
        "within_tie_band": [item[0] for item in within_tie],
        "primary_margin": primary_margin,
        "candidate_metrics": candidate_metrics,
    }


def _build_nested_chronological_split(
    train_df: pd.DataFrame,
    y_train: np.ndarray,
) -> tuple[pd.Index, pd.Index, date, list[date]] | None:
    """Build a strictly chronological inner train/val split respecting label maturity.

    Picks the latest inner cutoff date whose validation slice (`as_of >= cutoff`) has
    `>= 1` positive and `< len(val)` positives while leaving `>= 2` matured inner training
    decision dates satisfying `row.as_of < cutoff AND row.next_list_announce_date <= cutoff`.
    """
    unique_dates = sorted({_to_date(d) for d in train_df["as_of"] if _to_date(d) is not None})
    if len(unique_dates) < 3:
        return None

    as_of_series = train_df["as_of"].map(_to_date)
    for split_pos in range(len(unique_dates) - 1, 1, -1):
        cutoff = unique_dates[split_pos]
        val_mask = as_of_series >= cutoff
        inner_tr = select_matured_training_rows(train_df, cutoff_date=cutoff)
        if inner_tr.empty or inner_tr["as_of"].map(_to_date).nunique() < 2:
            continue
        y_in_tr = y_train[train_df.index.get_indexer(inner_tr.index)]
        y_in_va = y_train[val_mask.to_numpy()]
        if len(np.unique(y_in_tr)) < 2 or int(y_in_va.sum()) < 1 or int(y_in_va.sum()) == len(y_in_va):
            continue
        inner_tr_max_as_of = max(inner_tr["as_of"].map(_to_date))
        inner_tr_max_next = max(inner_tr["next_list_announce_date"].map(_to_date))
        assert inner_tr_max_as_of < cutoff, f"Inner chronology violation: {inner_tr_max_as_of} >= {cutoff}"
        assert inner_tr_max_next <= cutoff, f"Inner label maturity violation: {inner_tr_max_next} > {cutoff}"
        inner_val_dates = unique_dates[split_pos:]
        return inner_tr.index, train_df.index[val_mask], cutoff, inner_val_dates

    return None


def _tune_hgb_on_inner_split(
    X_in_tr: pd.DataFrame,
    y_in_tr: np.ndarray,
    X_in_va: pd.DataFrame,
    y_in_va: np.ndarray,
    cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], np.ndarray]:
    """Evaluate configured HGB hyper-parameter grid on an inner train/val split."""
    models_cfg = cfg.get("models") or {}
    val_cfg = cfg.get("validation") or {}
    seed = int(val_cfg.get("random_state", 42))

    default_params = dict(models_cfg.get("hist_gradient_boosting") or {})
    default_params.setdefault("random_state", seed)

    grid = list(models_cfg.get("hist_gradient_boosting_grid") or [])
    candidates_grid = grid if grid else [{}]

    best_params = dict(default_params)
    best_params["random_state"] = seed
    best_key: tuple[float, float] = (-1.0, -np.inf)  # maximize PR-AUC, tie-break minimize Brier (-brier)
    best_p_va: np.ndarray | None = None

    for cand in candidates_grid:
        params = dict(default_params)
        params.update(cand)
        params["random_state"] = seed
        clf = HistGradientBoostingClassifier(**params)
        clf.fit(X_in_tr, y_in_tr)
        p_va = np.clip(clf.predict_proba(X_in_va)[:, 1].astype(float), 0.0, 1.0)
        ap = float(average_precision_score(y_in_va, p_va))
        brier = float(brier_score_loss(y_in_va, p_va))
        key = (ap, -brier)
        if key > best_key:
            best_key = key
            best_params = params
            best_p_va = p_va

    assert best_p_va is not None
    return best_params, best_p_va


def _select_hgb_params(
    train_df: pd.DataFrame,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    cfg: Mapping[str, Any],
) -> dict[str, Any]:
    """Select HistGradientBoosting hyper-parameters strictly inside the fold's training window."""
    models_cfg = cfg.get("models") or {}
    val_cfg = cfg.get("validation") or {}
    seed = int(val_cfg.get("random_state", 42))

    default_params = dict(models_cfg.get("hist_gradient_boosting") or {})
    default_params.setdefault("random_state", seed)

    grid = models_cfg.get("hist_gradient_boosting_grid") or []
    if len(grid) <= 1:
        return default_params

    split = _build_nested_chronological_split(train_df, y_train)
    if split is None:
        return default_params

    inner_train_idx, inner_val_idx, _, _ = split
    X_in_tr = X_train.loc[inner_train_idx]
    y_in_tr = y_train[train_df.index.get_indexer(inner_train_idx)]
    X_in_va = X_train.loc[inner_val_idx]
    y_in_va = y_train[train_df.index.get_indexer(inner_val_idx)]

    best_params, _ = _tune_hgb_on_inner_split(X_in_tr, y_in_tr, X_in_va, y_in_va, cfg)
    return best_params


def select_model_in_training_window(
    train_df: pd.DataFrame,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Choose model family and HGB hyper-parameters strictly inside a matured training window.

    Uses the nested chronological split (enforcing `row.as_of < inner_cutoff` AND
    `row.next_list_announce_date <= inner_cutoff`) and applies the config-driven
    `models.selection` rule from `config/marginability_model.yml` on the inner
    validation slice. Never touches outer test-fold rows or metrics.
    """
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    models_cfg = model_cfg.get("models") or {}
    sel_cfg = models_cfg.get("selection") or {}
    val_cfg = model_cfg.get("validation") or {}
    seed = int(val_cfg.get("random_state", 42))
    top_k = int(val_cfg.get("review_budget_top_k", 20))

    candidates = [
        str(c).strip()
        for c in (sel_cfg.get("candidates") or ("logistic_regression", "hist_gradient_boosting"))
    ]
    if not candidates:
        candidates = ["logistic_regression", "hist_gradient_boosting"]

    default_hgb = dict(models_cfg.get("hist_gradient_boosting") or {})
    default_hgb.setdefault("random_state", seed)
    clean_default_hgb = {k: v for k, v in default_hgb.items() if k != "random_state"}

    unique_dates = sorted({_to_date(d) for d in train_df["as_of"] if _to_date(d) is not None})
    split = _build_nested_chronological_split(train_df, y_train)

    if split is None:
        fallback = candidates[0]
        return {
            "selection_scope": "nested_training_window",
            "selected_model": fallback,
            "selected_display_name": MODEL_DISPLAY_NAMES.get(fallback, fallback),
            "decided_by": "fallback_insufficient_inner_split",
            "primary_metric": str(sel_cfg.get("primary_metric", "macro_pr_auc")),
            "primary_higher_is_better": bool(sel_cfg.get("primary_higher_is_better", True)),
            "tie_band": float(sel_cfg.get("tie_band", 0.01)),
            "tie_breaker_metric": str(sel_cfg.get("tie_breaker_metric", "pooled_brier_score")),
            "tie_breaker_lower_is_better": bool(sel_cfg.get("tie_breaker_lower_is_better", True)),
            "candidates": candidates,
            "within_tie_band": [fallback],
            "primary_margin": None,
            "candidate_metrics": {},
            "selected_hgb_params": clean_default_hgb,
            "inner_split": {
                "available": False,
                "outer_train_rows": int(len(train_df)),
                "outer_train_positives": int(np.asarray(y_train, dtype=int).sum()),
                "outer_train_decision_dates": len(unique_dates),
                "outer_train_as_of_min": unique_dates[0].isoformat() if unique_dates else "",
                "outer_train_as_of_max": unique_dates[-1].isoformat() if unique_dates else "",
            },
        }

    inner_train_idx, inner_val_idx, inner_cutoff, inner_val_dates = split
    inner_tr_df = train_df.loc[inner_train_idx]
    inner_val_df = train_df.loc[inner_val_idx]
    X_in_tr = X_train.loc[inner_train_idx]
    y_in_tr = y_train[train_df.index.get_indexer(inner_train_idx)]
    X_in_va = X_train.loc[inner_val_idx]
    y_in_va = y_train[train_df.index.get_indexer(inner_val_idx)]

    # Tune HGB strictly on the inner chronological split (reused by both HGB and selected procedure)
    best_hgb_params, p_hgb_va = _tune_hgb_on_inner_split(X_in_tr, y_in_tr, X_in_va, y_in_va, model_cfg)
    clean_hgb_params = {k: v for k, v in best_hgb_params.items() if k != "random_state"}

    inner_preds: dict[str, np.ndarray] = {}
    for cand in candidates:
        if cand == "logistic_regression":
            lr_est, _, _ = _build_lr_estimator(model_cfg)
            lr_est.fit(X_in_tr, y_in_tr)
            inner_preds[cand] = np.clip(lr_est.predict_proba(X_in_va)[:, 1].astype(float), 0.0, 1.0)
        elif cand == "hist_gradient_boosting":
            inner_preds[cand] = p_hgb_va
        else:
            raise ValueError(f"Unsupported selection candidate {cand!r}")

    def _inner_candidate_metrics(c_name: str, p_vec: np.ndarray) -> dict[str, Any]:
        slice_prs: list[float] = []
        slice_rocs: list[float] = []
        slice_pks: list[float] = []
        slice_rks: list[float] = []
        group_cols = ["as_of", "exchange"] if "exchange" in inner_val_df.columns else ["as_of"]
        for _, grp in inner_val_df.groupby(group_cols, sort=True):
            pos = inner_val_df.index.get_indexer(grp.index)
            yg = y_in_va[pos]
            pg = p_vec[pos]
            fm = compute_fold_metrics(yg, pg, top_k=top_k)
            if fm["pr_auc"] is not None:
                slice_prs.append(float(fm["pr_auc"]))
            if fm["roc_auc"] is not None:
                slice_rocs.append(float(fm["roc_auc"]))
            if fm["precision_at_k"] is not None:
                slice_pks.append(float(fm["precision_at_k"]))
            if fm["recall_at_k"] is not None:
                slice_rks.append(float(fm["recall_at_k"]))
        pooled_pr = float(average_precision_score(y_in_va, p_vec))
        pooled_roc = float(roc_auc_score(y_in_va, p_vec))
        pooled_brier = float(brier_score_loss(y_in_va, p_vec))
        macro_pr = float(np.mean(slice_prs)) if slice_prs else pooled_pr
        macro_roc = float(np.mean(slice_rocs)) if slice_rocs else pooled_roc
        macro_pk = float(np.mean(slice_pks)) if slice_pks else None
        macro_rk = float(np.mean(slice_rks)) if slice_rks else None
        return {
            "display_name": MODEL_DISPLAY_NAMES.get(c_name, c_name),
            "macro_pr_auc": round(macro_pr, 6),
            "pooled_pr_auc": round(pooled_pr, 6),
            "macro_roc_auc": round(macro_roc, 6),
            "pooled_roc_auc": round(pooled_roc, 6),
            "macro_precision_at_k": round(macro_pk, 6) if macro_pk is not None else None,
            "macro_recall_at_k": round(macro_rk, 6) if macro_rk is not None else None,
            "pooled_brier_score": round(pooled_brier, 6),
        }

    inner_summary = {
        "models": {cand: _inner_candidate_metrics(cand, inner_preds[cand]) for cand in candidates}
    }
    selection = select_winning_model(inner_summary, model_cfg)
    selection["selection_scope"] = "nested_training_window"
    selection["selected_hgb_params"] = clean_hgb_params
    selection["inner_split"] = {
        "available": True,
        "inner_cutoff": inner_cutoff.isoformat(),
        "inner_train_rows": int(len(inner_train_idx)),
        "inner_train_positives": int(y_in_tr.sum()),
        "inner_train_decision_dates": int(inner_tr_df["as_of"].map(_to_date).nunique()),
        "inner_train_max_as_of": max(inner_tr_df["as_of"].map(_to_date)).isoformat(),
        "inner_train_max_next_announce_date": max(
            inner_tr_df["next_list_announce_date"].map(_to_date)
        ).isoformat(),
        "inner_val_rows": int(len(inner_val_idx)),
        "inner_val_positives": int(y_in_va.sum()),
        "inner_val_dates": [d.isoformat() for d in inner_val_dates],
        "outer_train_rows": int(len(train_df)),
        "outer_train_positives": int(np.asarray(y_train, dtype=int).sum()),
        "outer_train_decision_dates": len(unique_dates),
        "outer_train_as_of_min": unique_dates[0].isoformat(),
        "outer_train_as_of_max": unique_dates[-1].isoformat(),
    }
    return selection


def _merge_features_and_labels(
    features: pd.DataFrame,
    labels: pd.DataFrame,
    *,
    target_col: str,
) -> pd.DataFrame:
    f = features.copy()
    l = labels.copy()
    f["as_of"] = f["as_of"].map(_to_date)
    l["as_of"] = l["as_of"].map(_to_date)
    if "next_list_announce_date" in l.columns:
        l["next_list_announce_date"] = l["next_list_announce_date"].map(_to_date)
    f["exchange"] = f["exchange"].astype(str).str.strip().str.upper()
    l["exchange"] = l["exchange"].astype(str).str.strip().str.upper()
    f["ticker"] = f["ticker"].astype(str).str.strip().str.upper()
    l["ticker"] = l["ticker"].astype(str).str.strip().str.upper()

    # Drop duplicate label columns if already present on features
    label_meta_cols = [
        c
        for c in ("eligible", "newly_added_next", "removed_next", "next_list_announce_date", "exclusion_reason")
        if c in l.columns
    ]
    f = f.drop(columns=[c for c in label_meta_cols if c in f.columns], errors="ignore")

    merged = f.merge(
        l[["as_of", "exchange", "ticker"] + label_meta_cols],
        on=["as_of", "exchange", "ticker"],
        how="inner",
    )
    if merged.empty:
        return merged

    excl = merged["exclusion_reason"].fillna("").astype(str) if "exclusion_reason" in merged.columns else pd.Series("", index=merged.index)
    elig = merged["eligible"].astype(bool) if "eligible" in merged.columns else pd.Series(True, index=merged.index)

    if target_col == "newly_added_next":
        valid_mask = (excl == "") & elig & merged[target_col].notna()
    elif target_col == "removed_next":
        valid_mask = (excl == "") & (~elig) & merged[target_col].notna()
    else:
        valid_mask = (excl == "") & merged[target_col].notna()

    out = merged.loc[valid_mask].copy()
    out[target_col] = pd.to_numeric(out[target_col], errors="coerce").astype(int)
    out = out.sort_values(["as_of", "exchange", "ticker"], kind="mergesort").reset_index(drop=True)
    return out


def _aggregate_fold_group(
    folds: Sequence[dict[str, Any]],
    preds_df: pd.DataFrame,
    *,
    top_k: int,
    n_cal_bins: int,
    candidates: Sequence[str] = ("logistic_regression", "hist_gradient_boosting"),
) -> dict[str, Any]:
    """Compute macro averages (over included folds only) and pooled test metrics."""
    inc_folds = [f for f in folds if not f["excluded_from_average"]]
    exc_folds = [f for f in folds if f["excluded_from_average"]]

    selected_family_counts: dict[str, int] = {str(c): 0 for c in candidates}
    selected_family_counts_included: dict[str, int] = {str(c): 0 for c in candidates}
    for f in folds:
        fam = str(f.get("selected_family") or "").strip()
        if fam:
            selected_family_counts[fam] = selected_family_counts.get(fam, 0) + 1
            if not f["excluded_from_average"]:
                selected_family_counts_included[fam] = selected_family_counts_included.get(fam, 0) + 1

    total_rows = int(len(preds_df))
    total_pos = int(preds_df["y_true"].sum()) if total_rows > 0 else 0
    pooled_base_rate = (total_pos / total_rows) if total_rows > 0 else 0.0

    inc_preds = preds_df.loc[~preds_df["excluded_from_average"]] if not preds_df.empty else preds_df
    inc_rows = int(len(inc_preds))
    inc_pos = int(inc_preds["y_true"].sum()) if inc_rows > 0 else 0
    inc_base_rate = (inc_pos / inc_rows) if inc_rows > 0 else 0.0

    def _safe_mean(vals: list[float | None]) -> float | None:
        clean = [float(v) for v in vals if v is not None and np.isfinite(v)]
        return round(float(np.mean(clean)), 6) if clean else None

    models_summary: dict[str, dict[str, Any]] = {}
    for m_name in MODEL_NAMES:
        col = f"pred_{m_name}"
        macro_pr = _safe_mean([f["models"][m_name]["pr_auc"] for f in inc_folds])
        macro_roc = _safe_mean([f["models"][m_name]["roc_auc"] for f in inc_folds])
        macro_pk = _safe_mean([f["models"][m_name]["precision_at_k"] for f in inc_folds])
        macro_rk = _safe_mean([f["models"][m_name]["recall_at_k"] for f in inc_folds])
        macro_brier = _safe_mean([f["models"][m_name]["brier_score"] for f in inc_folds])

        if total_rows > 0 and 0 < total_pos < total_rows:
            y_all = preds_df["y_true"].to_numpy(dtype=int)
            p_all = np.clip(preds_df[col].to_numpy(dtype=float), 0.0, 1.0)
            pooled_pr = round(float(average_precision_score(y_all, p_all)), 6)
            pooled_roc = round(float(roc_auc_score(y_all, p_all)), 6)
            pooled_brier = round(float(brier_score_loss(y_all, p_all)), 6)
            mean_prob = round(float(np.mean(p_all)), 6)
            cal_bins = compute_calibration_bins(y_all, p_all, n_bins=n_cal_bins)
        else:
            pooled_pr = None
            pooled_roc = None
            pooled_brier = round(float(brier_score_loss(preds_df["y_true"], preds_df[col])), 6) if total_rows > 0 else None
            mean_prob = round(float(preds_df[col].mean()), 6) if total_rows > 0 else None
            cal_bins = []

        lift_pk = round(macro_pk / inc_base_rate, 3) if (macro_pk is not None and inc_base_rate > 0) else None
        models_summary[m_name] = {
            "display_name": MODEL_DISPLAY_NAMES.get(m_name, m_name),
            "macro_pr_auc": macro_pr,
            "macro_roc_auc": macro_roc,
            "macro_precision_at_k": macro_pk,
            "macro_recall_at_k": macro_rk,
            "macro_brier_score": macro_brier,
            "lift_precision_at_k_vs_base": lift_pk,
            "pooled_pr_auc": pooled_pr,
            "pooled_roc_auc": pooled_roc,
            "pooled_brier_score": pooled_brier,
            "mean_pred_prob": mean_prob,
            "calibration_bins": cal_bins,
        }

    return {
        "folds_evaluated": len(folds),
        "folds_included": len(inc_folds),
        "folds_excluded_lt_min_positives": len(exc_folds),
        "excluded_folds": [
            {
                "exchange": f["exchange"],
                "quarter": f["quarter"],
                "as_of": f["as_of"],
                "n_test": f["n_test"],
                "n_test_positives": f["n_test_positives"],
            }
            for f in exc_folds
        ],
        "review_budget_top_k": int(top_k),
        "test_rows": total_rows,
        "test_positives": total_pos,
        "base_rate": round(pooled_base_rate, 6),
        "included_test_rows": inc_rows,
        "included_test_positives": inc_pos,
        "included_base_rate": round(inc_base_rate, 6),
        "selected_family_counts": selected_family_counts,
        "selected_family_counts_included": selected_family_counts_included,
        "models": models_summary,
    }


def walk_forward(
    features: pd.DataFrame,
    labels: pd.DataFrame,
    cfg: Mapping[str, Any] | None = None,
    *,
    target_col: str = "newly_added_next",
) -> dict[str, Any]:
    """Run strict chronological walk-forward validation with label-maturity enforcement.

    Parameters
    ----------
    features:
        Feature matrix keyed by `(as_of, exchange, ticker)`.
    labels:
        Point-in-time labels from `risk.marginability.labels.build_labels`.
    cfg:
        Parsed `config/marginability_model.yml` mapping.
    target_col:
        `"newly_added_next"` (primary) or `"removed_next"` (secondary).

    Returns
    -------
    dict with keys:
      - `target`: target column name
      - `summary`: overall test-fold summary (macro over included folds + pooled test metrics)
      - `by_exchange`: per-exchange test-fold summaries
      - `folds`: per-(exchange, quarter) chronological fold metrics
      - `skipped_warmup_folds`: early folds skipped because matured training dates < `min_train_decision_dates`
      - `feature_names`: list of ML feature names used
      - `predictions`: DataFrame of pooled test-fold predictions (stripped when serialized to JSON)
    """
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    val_cfg = model_cfg.get("validation") or {}
    sel_cfg = (model_cfg.get("models") or {}).get("selection") or {}
    sel_candidates = [
        str(c).strip()
        for c in (sel_cfg.get("candidates") or ("logistic_regression", "hist_gradient_boosting"))
    ]
    min_train_dates = int(val_cfg.get("min_train_decision_dates", 4))
    min_fold_pos = int(val_cfg.get("min_fold_positives", 3))
    top_k = int(val_cfg.get("review_budget_top_k", 20))
    n_cal_bins = int(val_cfg.get("calibration_bins", 5))
    seed = int(val_cfg.get("random_state", 42))
    invert_baselines = target_col == "removed_next"

    panel = _merge_features_and_labels(features, labels, target_col=target_col)
    if panel.empty:
        empty_preds = pd.DataFrame(
            columns=["as_of", "exchange", "ticker", "y_true", "excluded_from_average"]
            + [f"pred_{m}" for m in MODEL_NAMES]
        )
        return {
            "target": target_col,
            "summary": _aggregate_fold_group(
                [], empty_preds, top_k=top_k, n_cal_bins=n_cal_bins, candidates=sel_candidates
            ),
            "by_exchange": {},
            "folds": [],
            "skipped_warmup_folds": [],
            "feature_names": [],
            "predictions": empty_preds,
        }

    X_all, feature_names = prepare_feature_matrix(panel, model_cfg)

    fold_keys = (
        panel[["as_of", "exchange"]]
        .drop_duplicates()
        .sort_values(["as_of", "exchange"], kind="mergesort")
        .to_records(index=False)
    )

    folds_out: list[dict[str, Any]] = []
    skipped_warmup: list[dict[str, Any]] = []
    pred_frames: list[pd.DataFrame] = []

    for as_of_d, ex in fold_keys:
        test_mask = (panel["as_of"] == as_of_d) & (panel["exchange"] == ex)
        test_df = panel.loc[test_mask]
        if test_df.empty:
            continue

        # STRICT LABEL MATURITY: training rows must satisfy as_of < as_of_d AND next_list_announce_date <= as_of_d
        train_df = select_matured_training_rows(panel, cutoff_date=as_of_d)
        n_train_dates = int(train_df["as_of"].nunique()) if not train_df.empty else 0
        y_train = train_df[target_col].to_numpy(dtype=int) if not train_df.empty else np.array([], dtype=int)

        if n_train_dates < min_train_dates or len(np.unique(y_train)) < 2:
            skipped_warmup.append(
                {
                    "exchange": str(ex),
                    "quarter": _quarter_label(as_of_d),
                    "as_of": as_of_d.isoformat(),
                    "n_test": int(len(test_df)),
                    "n_test_positives": int(test_df[target_col].sum()),
                    "matured_train_decision_dates": n_train_dates,
                    "reason": (
                        f"matured_train_dates={n_train_dates} < min_train_decision_dates={min_train_dates}"
                        if n_train_dates < min_train_dates
                        else "single_class_in_train"
                    ),
                }
            )
            continue

        train_max_as_of = max(train_df["as_of"])
        train_max_next = max(train_df["next_list_announce_date"])
        # Hard runtime assertion for zero leakage & strict label maturity
        assert train_max_as_of < as_of_d, f"Chronology violation: {train_max_as_of} >= {as_of_d}"
        assert train_max_next <= as_of_d, f"Label maturity violation: {train_max_next} > {as_of_d}"

        X_train = X_all.loc[train_df.index]
        X_test = X_all.loc[test_df.index]
        y_test = test_df[target_col].to_numpy(dtype=int)

        # Baselines (a) & (b)
        p_tier = score_tier_rule(test_df, model_cfg, invert=invert_baselines)
        p_pub = score_published_rule(test_df, model_cfg, invert=invert_baselines)

        # Nested model-family & HGB hyper-parameter selection strictly inside this fold's matured training window
        fold_selection = select_model_in_training_window(train_df, X_train, y_train, model_cfg)
        selected_family = str(fold_selection["selected_model"])
        hgb_params = dict(fold_selection.get("selected_hgb_params") or {})
        hgb_params["random_state"] = seed

        # Fixed Baseline (c): LogisticRegression on median-imputed + standardised features (fit strictly on train)
        lr_est, _, _ = _build_lr_estimator(model_cfg)
        lr_est.fit(X_train, y_train)
        p_lr = lr_est.predict_proba(X_test)[:, 1]

        # Fixed ML Model: HistGradientBoosting with hyper-parameters chosen strictly on training window
        hgb_clf = HistGradientBoostingClassifier(**hgb_params)
        hgb_clf.fit(X_train, y_train)
        p_hgb = hgb_clf.predict_proba(X_test)[:, 1]

        # Selected-procedure outer test predictions come strictly from the family chosen on the training window
        if selected_family == "logistic_regression":
            p_selected = p_lr
        elif selected_family == "hist_gradient_boosting":
            p_selected = p_hgb
        else:
            raise ValueError(f"Unsupported selected_family={selected_family!r}")

        preds_map = {
            SELECTED_PROCEDURE_MODEL: p_selected,
            "tier_rule": p_tier,
            "published_rule": p_pub,
            "logistic_regression": p_lr,
            "hist_gradient_boosting": p_hgb,
        }

        n_test = int(len(y_test))
        n_pos = int(y_test.sum())
        excluded_flag = bool(n_pos < min_fold_pos)
        next_d = test_df["next_list_announce_date"].iloc[0]

        fold_model_metrics = {
            m_name: compute_fold_metrics(y_test, p_vec, top_k=top_k)
            for m_name, p_vec in preds_map.items()
        }

        inner_meta = fold_selection.get("inner_split") or {}
        folds_out.append(
            {
                "exchange": str(ex),
                "quarter": _quarter_label(as_of_d),
                "as_of": as_of_d.isoformat(),
                "next_list_announce_date": next_d.isoformat() if next_d is not None else "",
                "n_train": int(len(train_df)),
                "n_train_positives": int(y_train.sum()),
                "n_train_decision_dates": n_train_dates,
                "train_max_as_of": train_max_as_of.isoformat(),
                "train_max_next_announce_date": train_max_next.isoformat(),
                "n_test": n_test,
                "n_test_positives": n_pos,
                "base_rate": round(n_pos / n_test, 6) if n_test > 0 else 0.0,
                "excluded_from_average": excluded_flag,
                "selected_family": selected_family,
                "selection_decided_by": str(fold_selection.get("decided_by", "")),
                "selection_inner_cutoff": str(inner_meta.get("inner_cutoff", "")),
                "selected_hgb_params": {k: v for k, v in hgb_params.items() if k != "random_state"},
                "models": fold_model_metrics,
            }
        )

        pred_frames.append(
            pd.DataFrame(
                {
                    "as_of": test_df["as_of"].tolist(),
                    "exchange": test_df["exchange"].tolist(),
                    "ticker": test_df["ticker"].tolist(),
                    "y_true": y_test,
                    "excluded_from_average": [excluded_flag] * n_test,
                    "pred_selected_procedure": p_selected,
                    "pred_tier_rule": p_tier,
                    "pred_published_rule": p_pub,
                    "pred_logistic_regression": p_lr,
                    "pred_hist_gradient_boosting": p_hgb,
                }
            )
        )

    pooled_preds = (
        pd.concat(pred_frames, ignore_index=True)
        if pred_frames
        else pd.DataFrame(
            columns=["as_of", "exchange", "ticker", "y_true", "excluded_from_average"]
            + [f"pred_{m}" for m in MODEL_NAMES]
        )
    )

    overall_summary = _aggregate_fold_group(
        folds_out, pooled_preds, top_k=top_k, n_cal_bins=n_cal_bins, candidates=sel_candidates
    )

    by_exchange: dict[str, dict[str, Any]] = {}
    for ex_k in sorted({f["exchange"] for f in folds_out}):
        ex_folds = [f for f in folds_out if f["exchange"] == ex_k]
        ex_preds = pooled_preds.loc[pooled_preds["exchange"] == ex_k]
        by_exchange[ex_k] = _aggregate_fold_group(
            ex_folds, ex_preds, top_k=top_k, n_cal_bins=n_cal_bins, candidates=sel_candidates
        )

    return {
        "target": target_col,
        "summary": overall_summary,
        "by_exchange": by_exchange,
        "folds": folds_out,
        "skipped_warmup_folds": skipped_warmup,
        "feature_names": feature_names,
        "predictions": pooled_preds,
    }


def train_final(
    features: pd.DataFrame,
    labels: pd.DataFrame,
    cfg: Mapping[str, Any] | None = None,
    *,
    output_path: Path | str | None = DEFAULT_MODEL_PATH,
    target_col: str = "newly_added_next",
    max_as_of_cutoff: date | None = None,
    model_type: str | None = None,
) -> dict[str, Any]:
    """Train on rows matured by the cutoff (today by default) and save to joblib."""
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    val_cfg = model_cfg.get("validation") or {}
    models_cfg = model_cfg.get("models") or {}
    seed = int(val_cfg.get("random_state", 42))
    max_artifact_mb = float(models_cfg.get("max_artifact_mb", 5.0))

    panel = _merge_features_and_labels(features, labels, target_col=target_col)
    cutoff = max_as_of_cutoff if max_as_of_cutoff is not None else date.today()
    panel = select_matured_training_rows(panel, cutoff_date=cutoff)
    if panel.empty:
        raise ValueError(f"No valid training rows available for target={target_col!r}")

    X, feature_names = prepare_feature_matrix(panel, model_cfg)
    y = panel[target_col].to_numpy(dtype=int)
    if len(np.unique(y)) < 2:
        raise ValueError(f"Final training set has single class for target={target_col!r}")

    window_selection: dict[str, Any] | None = None
    if model_type is None:
        window_selection = select_model_in_training_window(panel, X, y, model_cfg)
        chosen_type = str(window_selection["selected_model"]).strip()
    else:
        chosen_type = str(model_type).strip()

    if chosen_type == "logistic_regression":
        clf, prob_calibrated, cal_method = _build_lr_estimator(model_cfg)
        clf.fit(X, y)
        selected_params: dict[str, Any] = dict(models_cfg.get("logistic_regression") or {})
        selected_params["random_state"] = seed
        selected_params["calibration_method"] = cal_method
        if isinstance(clf, PriorCalibratedClassifier):
            selected_params["prior_rate"] = round(float(clf.prior_rate_), 6)
    elif chosen_type == "hist_gradient_boosting":
        if window_selection is not None and window_selection.get("selected_hgb_params"):
            selected_params = dict(window_selection["selected_hgb_params"])
        else:
            selected_params = _select_hgb_params(panel, X, y, model_cfg)
        selected_params["random_state"] = seed
        clf = HistGradientBoostingClassifier(**selected_params)
        clf.fit(X, y)
        prob_calibrated = True
        cal_method = "native_log_loss"
    else:
        raise ValueError(f"Unsupported model_type={chosen_type!r}; expected 'logistic_regression' or 'hist_gradient_boosting'")

    score_semantics = "calibrated_probability" if prob_calibrated else "uncalibrated_score"

    medians = {col: (float(X[col].median()) if X[col].notna().any() else 0.0) for col in feature_names}
    stds = {col: (float(X[col].std(ddof=0)) if X[col].notna().any() else 0.0) for col in feature_names}

    bundle: dict[str, Any] = {
        "model": clf,
        "model_type": chosen_type,
        "probability_calibrated": bool(prob_calibrated),
        "calibration_method": cal_method,
        "score_semantics": score_semantics,
        "model_version": str(model_cfg.get("model_version", "0.1.0")),
        "target": target_col,
        "feature_names": feature_names,
        "feature_medians": medians,
        "feature_stds": stds,
        "selected_params": selected_params,
        "config_hash": compute_config_hash(model_cfg),
        "trained_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trained_on_rows": int(len(panel)),
        "trained_on_positives": int(y.sum()),
        "trained_base_rate": round(float(y.mean()), 6),
        "trained_as_of_min": min(panel["as_of"]).isoformat(),
        "trained_as_of_max": max(panel["as_of"]).isoformat(),
        "trained_max_next_announce_date": max(
            d for d in panel["next_list_announce_date"] if d is not None
        ).isoformat(),
    }
    if window_selection is not None:
        bundle["model_selection"] = window_selection

    if output_path is not None:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            joblib.dump(bundle, tmp, compress=3)
            size_bytes = tmp.stat().st_size
            size_mb = size_bytes / (1024 * 1024)
            if size_mb > max_artifact_mb:
                raise ValueError(
                    f"Model artifact {size_mb:.2f} MB exceeds configured limit {max_artifact_mb:.2f} MB"
                )
            os.replace(tmp, target)
            bundle["artifact_size_bytes"] = int(size_bytes)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    return bundle


def _strip_predictions_for_json(wf_result: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in wf_result.items() if k != "predictions"}


def save_eval_json(payload: Mapping[str, Any], path: Path | str = DEFAULT_EVAL_PATH) -> Path:
    """Atomically write `data/marginability_eval.json`."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return target


def _fmt_pct(val: float | None, digits: int = 2) -> str:
    if val is None or not np.isfinite(val):
        return "n/a"
    return f"{val * 100.0:.{digits}f}%"


def _fmt_num(val: float | None, digits: int = 4) -> str:
    if val is None or not np.isfinite(val):
        return "n/a"
    return f"{val:.{digits}f}"


def _fmt_md_table(headers: Sequence[str], aligns: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    out = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(aligns) + "|",
    ]
    for r in rows:
        out.append("| " + " | ".join(str(x) for x in r) + " |")
    return out


def render_marginability_validation_section(
    eval_payload: Mapping[str, Any],
    audit_payload: Mapping[str, Any] | None = None,
) -> str:
    """Render `## 6. Marginability vs official lists` Markdown section from real evaluation outputs."""
    primary = eval_payload["primary"]
    summ = primary["summary"]
    by_ex = primary.get("by_exchange") or {}
    folds = primary.get("folds") or []
    skipped_warm = primary.get("skipped_warmup_folds") or []
    secondary = eval_payload.get("secondary")
    model_meta = eval_payload.get("model_artifact") or {}
    model_sel = eval_payload.get("model_selection") or {}
    selected_model = str(
        model_sel.get("selected_model") or model_meta.get("model_type") or "hist_gradient_boosting"
    )
    top_k = int(summ.get("review_budget_top_k", 20))

    def _fmt_family_counts(counts: Mapping[str, Any] | None) -> str:
        if not counts:
            return "n/a"
        parts = []
        for fam_key, short_lbl in (
            ("hist_gradient_boosting", "HGB"),
            ("logistic_regression", "LR"),
        ):
            if fam_key in counts:
                parts.append(f"{short_lbl}: {int(counts[fam_key])}")
        for fam_key, val in counts.items():
            if fam_key not in ("hist_gradient_boosting", "logistic_regression"):
                parts.append(f"{fam_key}: {int(val)}")
        return ", ".join(parts) if parts else "n/a"

    fold_counts_all = summ.get("selected_family_counts") or {}
    fold_counts_inc = summ.get("selected_family_counts_included") or {}

    lines: list[str] = [
        "## 6. Marginability vs official lists",
        "",
        "Walk-forward evaluation forecasting which currently-marginable HOSE + HNX common stocks will be "
        "**newly added** to the exchange's next quarterly official non-marginable securities list "
        "(`newly_added_next`, ground truth from official HOSE/HNX exchange lists — never self-generated).",
        "",
        "- **Label & Eligibility**: Eligible common stock at decision announce date `t` (not on official list "
        "`announce_date <= t`, listed `>= 180` days, non-ETF, not delisted before next full list); `y = 1` if "
        "present on the next strictly adjacent quarterly full list.",
        "- **Strict Walk-Forward, Label Maturity & Nested Selection**: Chronological folds by `(as_of, exchange)` "
        "with minimum `4` matured training decision dates prior to the first test fold. In fold `t`, a training row "
        "is usable **only if** `row.as_of < t` **and** `row.next_list_announce_date <= t` (preventing both "
        "within-exchange and cross-exchange future-label leakage). Both model family (`logistic_regression` vs "
        "`hist_gradient_boosting`) and HistGradientBoosting hyper-parameters are selected strictly inside each "
        "fold's matured training window via a nested chronological split obeying the same maturity rule, then scored "
        "out of sample on fold `t` (reported below as the headline **Selected Procedure** row). The production "
        "artifact family is selected by the exact same rule on the latest matured training window, never on outer "
        "test-fold metrics.",
        f"- **Test-Fold Coverage**: **{summ['folds_evaluated']}** test folds evaluated (**{summ['folds_included']}** "
        f"included in macro averages, **{summ['folds_excluded_lt_min_positives']}** flagged & excluded for `< 3` "
        f"positives; **{len(skipped_warm)}** initial warmup folds skipped before 4 matured training dates). "
        f"Pooled test set: **{summ['test_rows']:,}** stock-quarters, **{summ['test_positives']}** newly-added "
        f"positives (base rate **{_fmt_pct(summ['base_rate'])}**; included-fold base rate "
        f"**{_fmt_pct(summ['included_base_rate'])}**). Per-fold nested family picks: **{_fmt_family_counts(fold_counts_all)}** "
        f"(included folds: **{_fmt_family_counts(fold_counts_inc)}**).",
        f"- **Desk Review Budget**: Top **{top_k}** ranked stocks per exchange per quarter (`review_budget_top_k={top_k}`).",
    ]
    if model_meta:
        size_kb = float(model_meta.get("artifact_size_bytes", 0)) / 1024.0
        cal_method = str(model_meta.get("calibration_method", "native_log_loss"))
        score_sem = str(model_meta.get("score_semantics", "calibrated_probability"))
        lines.append(
            f"- **Production Artifact**: `models/marginability.joblib` (`model_type={model_meta.get('model_type', selected_model)}`, "
            f"selected on latest matured training window, `calibration={cal_method}`, `score_semantics={score_sem}`, "
            f"`model_version={model_meta.get('model_version', '0.1.0')}`, "
            f"`{size_kb:.1f} KB` <= 5.0 MB limit, trained on **{model_meta.get('trained_on_rows', 0):,}** rows / "
            f"**{model_meta.get('trained_on_positives', 0)}** positives, `config_hash={str(model_meta.get('config_hash', ''))[:12]}`)."
        )

    lines += ["", "### Overall Walk-Forward Comparison (Test Folds Only)", ""]
    overall_rows = []
    for m_name in MODEL_NAMES:
        if m_name not in summ["models"]:
            continue
        ms = summ["models"][m_name]
        lift_s = f"{ms['lift_precision_at_k_vs_base']:.2f}x" if ms.get("lift_precision_at_k_vs_base") is not None else "n/a"
        label = f"**{ms['display_name']}**" if m_name == SELECTED_PROCEDURE_MODEL else ms["display_name"]
        overall_rows.append(
            [
                label,
                _fmt_num(ms["macro_pr_auc"]),
                _fmt_num(ms["pooled_pr_auc"]),
                _fmt_num(ms["macro_roc_auc"]),
                _fmt_num(ms["pooled_roc_auc"]),
                _fmt_pct(ms["macro_precision_at_k"]),
                lift_s,
                _fmt_pct(ms["macro_recall_at_k"]),
                _fmt_num(ms["pooled_brier_score"]),
            ]
        )
    lines += _fmt_md_table(
        [
            "Model / Baseline",
            "Macro PR-AUC",
            "Pooled PR-AUC",
            "Macro ROC-AUC",
            "Pooled ROC-AUC",
            f"Macro P@{top_k}",
            f"Lift@{top_k}",
            f"Macro R@{top_k}",
            "Pooled Brier",
        ],
        ["---", "---:", "---:", "---:", "---:", "---:", "---:", "---:", "---:"],
        overall_rows,
    )

    # Model selection rule & outcome paragraph (strictly from config + data/marginability_eval.json)
    if model_sel:
        tie_band = float(model_sel.get("tie_band", 0.01))
        margin = model_sel.get("primary_margin")
        decided_by = str(model_sel.get("decided_by", "primary_metric"))
        cand_metrics = model_sel.get("candidate_metrics") or {}
        lr_in = cand_metrics.get("logistic_regression") or {}
        hgb_in = cand_metrics.get("hist_gradient_boosting") or {}
        inner_sp = model_sel.get("inner_split") or {}
        sel_proc_ms = (summ.get("models") or {}).get(SELECTED_PROCEDURE_MODEL) or {}
        cal_method = str(model_meta.get("calibration_method", "prior_odds" if selected_model == "logistic_regression" else "native_log_loss"))
        prob_cal = bool(model_meta.get("probability_calibrated", True))
        winner_label = (
            "Logistic Regression"
            if selected_model == "logistic_regression"
            else ("HistGradientBoosting" if selected_model == "hist_gradient_boosting" else selected_model)
        )
        if decided_by == "tie_breaker_calibration":
            decision_clause = (
                f"Because the inner Macro PR-AUC gap (**{_fmt_num(margin)}**) lies within the **{tie_band:.4f}** tie band, "
                f"the tie-breaker selects the better-calibrated model by lowest inner Pooled Brier score: "
                f"**{winner_label}** (`{selected_model}`)."
            )
        elif decided_by == "fallback_insufficient_inner_split":
            decision_clause = (
                f"Because the training window lacked sufficient matured history for an inner chronological split, "
                f"selection falls back to configured candidate **{winner_label}** (`{selected_model}`)."
            )
        else:
            decision_clause = (
                f"Because the inner Macro PR-AUC advantage (**{_fmt_num(margin)}**) exceeds the **{tie_band:.4f}** tie band, "
                f"**{winner_label}** (`{selected_model}`) wins on the primary "
                f"criterion and is shipped as `models/marginability.joblib`."
            )
        if selected_model == "logistic_regression":
            cal_clause = (
                "Prior-odds calibration subtracts `log((1 - pi) / pi)` using only each training fold's prevalence "
                f"(`calibration_method={cal_method}`); the final fit uses its matured training rows. "
                "This preserves within-fold ranking but assumes a prior shift and does not guarantee empirical calibration."
                if prob_cal
                else "Calibration is disabled in config, so its bundle outputs are explicitly labelled `uncalibrated_score`."
            )
        else:
            cal_clause = (
                f"It uses native log-loss probabilities (`calibration_method={cal_method}`); "
                "log-loss training alone does not guarantee empirical calibration."
            )
        inner_window_clause = ""
        if inner_sp.get("available"):
            inner_window_clause = (
                f"Applying the exact same rule to the latest matured training window "
                f"(`{inner_sp.get('outer_train_as_of_min')}..{inner_sp.get('outer_train_as_of_max')}`, "
                f"nested inner cutoff `{inner_sp.get('inner_cutoff')}`, **{inner_sp.get('inner_val_rows', 0):,}** "
                f"inner validation rows / **{inner_sp.get('inner_val_positives', 0)}** positives), "
                f"Logistic Regression achieves inner Macro PR-AUC **{_fmt_num(lr_in.get('macro_pr_auc'))}** "
                f"(inner Pooled Brier **{_fmt_num(lr_in.get('pooled_brier_score'))}**) versus HistGradientBoosting "
                f"inner Macro PR-AUC **{_fmt_num(hgb_in.get('macro_pr_auc'))}** "
                f"(inner Pooled Brier **{_fmt_num(hgb_in.get('pooled_brier_score'))}**). "
            )
        lines += [
            "",
            "### Model Selection",
            "",
            f"Selection is governed by `config/marginability_model.yml` (`models.selection`): candidate ML models "
            f"(`logistic_regression`, `hist_gradient_boosting`) are ranked strictly inside each fold's matured training "
            f"window via the nested chronological split on **Macro PR-AUC** (`primary_metric=macro_pr_auc`), with a "
            f"**{tie_band:.4f}** tie band broken by lowest **Pooled Brier** (`tie_breaker_metric=pooled_brier_score`). "
            f"Across the **{summ['folds_evaluated']}** evaluated outer walk-forward folds (**{summ['folds_included']}** included), "
            f"nested training-window selection picked **{_fmt_family_counts(fold_counts_all)}** "
            f"(included folds: **{_fmt_family_counts(fold_counts_inc)}**), yielding headline **Selected Procedure** "
            f"outer test metrics of Macro PR-AUC **{_fmt_num(sel_proc_ms.get('macro_pr_auc'))}**, "
            f"Macro P@{top_k} **{_fmt_pct(sel_proc_ms.get('macro_precision_at_k'))}**, "
            f"Macro R@{top_k} **{_fmt_pct(sel_proc_ms.get('macro_recall_at_k'))}**, and "
            f"Pooled Brier **{_fmt_num(sel_proc_ms.get('pooled_brier_score'))}**. "
            f"{inner_window_clause}{decision_clause} {cal_clause} "
            "Outer walk-forward test folds are never used to select the production model family or HGB hyper-parameters.",
        ]

    # Per-exchange tables
    lines += ["", "### Per-Exchange Walk-Forward Results (HOSE vs HNX)", ""]
    for ex in sorted(by_ex.keys()):
        es = by_ex[ex]
        ex_picks = _fmt_family_counts(es.get("selected_family_counts"))
        lines += [
            f"#### {ex} — **{es['folds_evaluated']}** test folds (**{es['folds_included']}** included, "
            f"**{es['folds_excluded_lt_min_positives']}** excluded `< 3` pos; picked: **{ex_picks}**) | "
            f"**{es['test_rows']:,}** rows | **{es['test_positives']}** positives (base rate **{_fmt_pct(es['base_rate'])}**)",
            "",
        ]
        ex_rows = []
        for m_name in MODEL_NAMES:
            if m_name not in es["models"]:
                continue
            ms = es["models"][m_name]
            lift_s = f"{ms['lift_precision_at_k_vs_base']:.2f}x" if ms.get("lift_precision_at_k_vs_base") is not None else "n/a"
            label = f"**{ms['display_name']}**" if m_name == SELECTED_PROCEDURE_MODEL else ms["display_name"]
            ex_rows.append(
                [
                    label,
                    _fmt_num(ms["macro_pr_auc"]),
                    _fmt_num(ms["pooled_pr_auc"]),
                    _fmt_num(ms["macro_roc_auc"]),
                    _fmt_pct(ms["macro_precision_at_k"]),
                    lift_s,
                    _fmt_pct(ms["macro_recall_at_k"]),
                    _fmt_num(ms["pooled_brier_score"]),
                ]
            )
        lines += _fmt_md_table(
            [
                "Model / Baseline",
                "Macro PR-AUC",
                "Pooled PR-AUC",
                "Macro ROC-AUC",
                f"Macro P@{top_k}",
                f"Lift@{top_k}",
                f"Macro R@{top_k}",
                "Pooled Brier",
            ],
            ["---", "---:", "---:", "---:", "---:", "---:", "---:", "---:"],
            ex_rows,
        )
        lines.append("")

    # Calibration table for the unbiased selected procedure (pooled outer test predictions)
    if SELECTED_PROCEDURE_MODEL in (summ.get("models") or {}):
        cal_model_key = SELECTED_PROCEDURE_MODEL
        cal_model_label = MODEL_DISPLAY_NAMES[SELECTED_PROCEDURE_MODEL]
    else:
        cal_model_key = selected_model if selected_model in (summ.get("models") or {}) else "hist_gradient_boosting"
        cal_model_label = "Logistic Regression" if cal_model_key == "logistic_regression" else "HistGradientBoosting"
    sel_cal = summ["models"][cal_model_key].get("calibration_bins") or []
    if sel_cal:
        lines += [
            f"### Calibration Reliability (Pooled Test Predictions: {cal_model_label})",
            "",
        ]
        lines += _fmt_md_table(
            ["Bin", "Prob Range", "Count", "Positives", "Mean Pred Prob", "Observed Rate"],
            ["---:", "---", "---:", "---:", "---:", "---:"],
            [
                [
                    b["bin"],
                    f"[{b['p_min']:.4f}, {b['p_max']:.4f}]",
                    b["count"],
                    b["positives"],
                    _fmt_pct(b["mean_predicted_prob"]),
                    _fmt_pct(b["observed_rate"]),
                ]
                for b in sel_cal
            ],
        )
        lines.append("")

    # Per-quarter table
    lines += [
        "### Per-Quarter Walk-Forward Breakdown",
        "",
    ]
    q_rows = []
    for f in folds:
        m_tier = f["models"]["tier_rule"]
        m_pub = f["models"]["published_rule"]
        m_lr = f["models"]["logistic_regression"]
        m_hgb = f["models"]["hist_gradient_boosting"]
        m_sel = f["models"].get(SELECTED_PROCEDURE_MODEL) or f["models"][cal_model_key]
        fam = str(f.get("selected_family") or "")
        picked_short = "LR" if fam == "logistic_regression" else ("HGB" if fam == "hist_gradient_boosting" else (fam or "n/a"))
        status = "EXCL (<3 pos)" if f["excluded_from_average"] else "INC"
        q_rows.append(
            [
                f["exchange"],
                f["quarter"],
                f["as_of"],
                f["n_test"],
                f["n_test_positives"],
                _fmt_pct(f["base_rate"]),
                status,
                picked_short,
                _fmt_num(m_tier["pr_auc"], 3),
                _fmt_num(m_pub["pr_auc"], 3),
                _fmt_num(m_lr["pr_auc"], 3),
                _fmt_num(m_hgb["pr_auc"], 3),
                _fmt_num(m_sel["pr_auc"], 3),
                _fmt_pct(m_sel["precision_at_k"], 1),
                _fmt_pct(m_sel["recall_at_k"], 1),
            ]
        )
    lines += _fmt_md_table(
        [
            "Exch",
            "Quarter",
            "As-Of",
            "N",
            "Pos",
            "Base Rate",
            "Avg Flag",
            "Picked",
            "Tier PR",
            "Pub PR",
            "LR PR",
            "HGB PR",
            "Sel PR",
            f"Sel P@{top_k}",
            f"Sel R@{top_k}",
        ],
        ["---", "---", "---", "---:", "---:", "---:", "---", "---", "---:", "---:", "---:", "---:", "---:", "---:", "---:"],
        q_rows,
    )
    lines.append("")

    # Explicitly enumerate per-fold picked counts and excluded folds (< 3 positives)
    if fold_counts_all:
        lines.append(
            f"- **Per-fold nested family selection counts (all {summ['folds_evaluated']} folds)**: "
            f"{_fmt_family_counts(fold_counts_all)} (included {summ['folds_included']} folds: {_fmt_family_counts(fold_counts_inc)})."
        )
    exc_folds = summ.get("excluded_folds") or []
    if exc_folds:
        exc_list = ", ".join(
            f"{ef['exchange']} {ef['quarter']} ({ef['as_of']}, {ef['n_test_positives']} pos / {ef['n_test']} rows)"
            for ef in exc_folds
        )
        lines.append(
            f"- **Folds excluded from macro averages (`< 3` positives, count={len(exc_folds)})**: {exc_list}."
        )
    else:
        lines.append("- **Folds excluded from macro averages (`< 3` positives)**: 0.")

    if skipped_warm:
        warm_list = ", ".join(
            f"{sf['exchange']} {sf['quarter']} ({sf['as_of']}, {sf['n_test_positives']} pos)"
            for sf in skipped_warm
        )
        lines.append(
            f"- **Warmup folds skipped (`< 4` matured training dates, count={len(skipped_warm)})**: {warm_list}."
        )
    lines.append("")

    # Secondary task (`removed_next`) when viable
    if secondary and secondary.get("summary", {}).get("folds_evaluated", 0) > 0:
        ss = secondary["summary"]
        sec_picks = _fmt_family_counts(ss.get("selected_family_counts"))
        lines += [
            "### Secondary Task: Removals from Official Non-Marginable List (`removed_next`)",
            "",
            f"Evaluated on currently-ineligible stocks (`eligible == False`) because kept positives exceed the "
            f"configured `>= 50` viability gate: **{ss['folds_evaluated']}** test folds (**{ss['folds_included']}** "
            f"included, **{ss['folds_excluded_lt_min_positives']}** excluded `< 3` pos; nested family picks: "
            f"**{sec_picks}**), **{ss['test_rows']:,}** stock-quarters, **{ss['test_positives']}** removals "
            f"(base rate **{_fmt_pct(ss['base_rate'])}**). Rule baselines are inverted (`1 - rule`, predicting "
            "recovery for non-distressed stocks).",
            "",
        ]
        sec_rows = []
        for m_name in MODEL_NAMES:
            if m_name not in ss["models"]:
                continue
            ms = ss["models"][m_name]
            label = f"**{ms['display_name']}**" if m_name == SELECTED_PROCEDURE_MODEL else ms["display_name"]
            sec_rows.append(
                [
                    label,
                    _fmt_num(ms["macro_pr_auc"]),
                    _fmt_num(ms["pooled_pr_auc"]),
                    _fmt_num(ms["macro_roc_auc"]),
                    _fmt_pct(ms["macro_precision_at_k"]),
                    _fmt_pct(ms["macro_recall_at_k"]),
                    _fmt_num(ms["pooled_brier_score"]),
                ]
            )
        lines += _fmt_md_table(
            [
                "Model / Baseline",
                "Macro PR-AUC",
                "Pooled PR-AUC",
                "Macro ROC-AUC",
                f"Macro P@{top_k}",
                f"Macro R@{top_k}",
                "Pooled Brier",
            ],
            ["---", "---:", "---:", "---:", "---:", "---:", "---:"],
            sec_rows,
        )
        lines.append("")

    # Excluded rows & data coverage (from marginability_audit.json)
    lbl_audit = (audit_payload or {}).get("labels") or {}
    feat_audit = (audit_payload or {}).get("features") or {}
    lines += [
        "### Excluded Rows, Missing History & Limitations",
        "",
    ]
    if lbl_audit or feat_audit:
        excls = lbl_audit.get("exclusions") or {}
        skipped_dts = lbl_audit.get("skipped_decision_dates") or {}
        dropped_by_ex = feat_audit.get("dropped_by_exchange") or {}
        lines += [
            f"- **Label-stage exclusions** (out of **{lbl_audit.get('total_rows', 0):,}** total candidate rows): "
            f"`listing_lt_6m` (**{excls.get('listing_lt_6m', 0)}** newly listed stocks `< 180` days), "
            f"`delisted_before_next_list` (**{excls.get('delisted_before_next_list', 0)}** stocks exiting before the "
            f"next full list — excluded rather than labelled 0), `non_common_stock` (**{excls.get('non_common_stock', 0)}**).",
            f"- **Skipped non-adjacent decision dates**: HNX missing-quarter gaps "
            f"`{', '.join(skipped_dts.get('HNX', {}).get('quarter_gap', [])) or 'none'}` (no full list published in "
            "2023Q1 or 2024Q2 — transitions across gaps are never used as 'next'); terminal quarters with no next list "
            f"yet (`HOSE {', '.join(skipped_dts.get('HOSE', {}).get('no_next_list', []))}`, "
            f"`HNX {', '.join(skipped_dts.get('HNX', {}).get('no_next_list', []))}`).",
            f"- **Missing price history (never filled)**: **{feat_audit.get('dropped_missing_price', 0):,}** rows "
            f"dropped across `data/marginability_features.parquet` (`HNX: {dropped_by_ex.get('HNX', 0):,}`, "
            f"`HOSE: {dropped_by_ex.get('HOSE', 0):,}`) — overwhelmingly 2018Q1–2019Q4 HNX quarters predating the "
            f"2020-01-02 full-market OHLCV backfill start. Retained: **{feat_audit.get('rows_out', 0):,}** feature rows "
            f"(**{feat_audit.get('eligible_valid_rows_kept', 0):,}** primary eligible rows with "
            f"**{feat_audit.get('eligible_newly_added_positives_kept', 0)}** positives; "
            f"**{feat_audit.get('ineligible_valid_rows_kept', 0):,}** secondary rows with "
            f"**{feat_audit.get('ineligible_removed_positives_kept', 0)}** removals).",
        ]
    lines += [
        "- **HOSE History Starts 2022Q1**: Official HOSE quarterly non-marginable PDFs on `api.hsx.vn` begin "
        "`2022-01-05` (19 adjacent transitions through 2026Q3), whereas HNX spans `2020Q1–2026Q3` in the OHLCV window "
        "(23 adjacent transitions). Early HOSE folds (`2022Q1–2022Q4`) therefore rely primarily on HNX training history.",
        "- **Partial Historical Disclosure Depth**: Vietcap IQ PIT financials (`public_date`) cover `2018Q1–2026Q3` and "
        "HOSE violation notices cover `2021-12+`, but HOSE issuer status/audit-opinion CMS history begins `2025-05-05` "
        "(Phase 0 §2). Pre-2025 status flags are sparse; daily archival accumulates going forward.",
        "- **Universe Survivorship Caveat**: `universe_history.csv` covers the 711 currently-listed common stocks plus "
        "15 verified `delisted_ohlcv` tickers; historical delisted/UPCoM-migrated names outside those two sets are absent.",
        "",
    ]

    return "\n".join(lines)


def update_validation_report_marginability_section(
    report_path: Path | str = DEFAULT_VALIDATION_REPORT_PATH,
    *,
    eval_payload: Mapping[str, Any] | None = None,
    audit_payload: Mapping[str, Any] | None = None,
    eval_path: Path | str = DEFAULT_EVAL_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
) -> Path:
    """Insert or replace `## 6. Marginability vs official lists` in `docs/validation_report.md` idempotently."""
    target = Path(report_path)
    if eval_payload is None:
        ep = Path(eval_path)
        if not ep.exists():
            return target
        eval_payload = json.loads(ep.read_text(encoding="utf-8"))
    if audit_payload is None:
        ap = Path(audit_path)
        audit_payload = json.loads(ap.read_text(encoding="utf-8")) if ap.exists() else {}

    section_md = render_marginability_validation_section(eval_payload, audit_payload).rstrip() + "\n"

    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Walk-Forward Quantitative Validation Report\n\n" + section_md, encoding="utf-8")
        return target

    text = target.read_text(encoding="utf-8")

    # 1. Remove any existing "## 6. Marginability vs official lists" section up to the next "## " heading
    pattern_existing = re.compile(
        r"(?ms)^## 6\. Marginability vs official lists\b.*?(?=^## \d+\. |\Z)"
    )
    if pattern_existing.search(text):
        text = pattern_existing.sub("", text)

    # 2. Insert before Known Limitations (renumbering ## 6. Known Limitations -> ## 7. Known Limitations)
    lim_pattern = re.compile(r"(?m)^## (?:6|7)\. Known Limitations & Survivorship Disclosure\b")
    m_lim = lim_pattern.search(text)
    if m_lim:
        before = text[: m_lim.start()].rstrip() + "\n\n"
        after = lim_pattern.sub("## 7. Known Limitations & Survivorship Disclosure", text[m_lim.start() :], count=1)
        new_text = before + section_md + "\n" + after.lstrip("\n")
    else:
        new_text = text.rstrip() + "\n\n" + section_md

    target.write_text(new_text, encoding="utf-8")
    return target


def run_training_pipeline(
    *,
    features_path: Path | str = DEFAULT_FEATURES_PATH,
    labels_path: Path | str = DEFAULT_LABELS_PATH,
    audit_path: Path | str = DEFAULT_AUDIT_PATH,
    model_output_path: Path | str = DEFAULT_MODEL_PATH,
    eval_output_path: Path | str = DEFAULT_EVAL_PATH,
    report_path: Path | str | None = DEFAULT_VALIDATION_REPORT_PATH,
    config_path: Path | str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run full Task 3 walk-forward validation, final model training, eval JSON, and report update."""
    cfg = load_marginability_config(config_path)
    features = pd.read_parquet(features_path)
    labels = load_labels(labels_path)
    audit_payload = (
        json.loads(Path(audit_path).read_text(encoding="utf-8"))
        if Path(audit_path).exists()
        else {}
    )

    primary_wf = walk_forward(features, labels, cfg, target_col="newly_added_next")

    # Secondary task (`removed_next`) if positives >= configured threshold (default 50)
    min_rem = int((cfg.get("labels") or {}).get("min_removed_positives_for_secondary", 50))
    sec_panel = _merge_features_and_labels(features, labels, target_col="removed_next")
    sec_pos = int(sec_panel["removed_next"].sum()) if not sec_panel.empty else 0
    secondary_wf = (
        walk_forward(features, labels, cfg, target_col="removed_next")
        if sec_pos >= min_rem
        else None
    )

    # Production artifact family is chosen strictly on the latest matured training window
    # via the same nested chronological selection rule — never from outer walk-forward test metrics.
    bundle = train_final(
        features,
        labels,
        cfg,
        output_path=model_output_path,
        target_col="newly_added_next",
        model_type=None,
    )
    selection = dict(bundle.get("model_selection") or {})
    selection["walk_forward_fold_counts"] = dict(
        primary_wf["summary"].get("selected_family_counts") or {}
    )
    selection["walk_forward_included_fold_counts"] = dict(
        primary_wf["summary"].get("selected_family_counts_included") or {}
    )

    eval_payload: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model_version": bundle["model_version"],
        "config_hash": bundle["config_hash"],
        "label_maturity_rule": "row.as_of < fold_as_of AND row.next_list_announce_date <= fold_as_of",
        "model_selection": selection,
        "model_artifact": {
            "path": str(Path(model_output_path).name),
            "model_type": bundle["model_type"],
            "probability_calibrated": bundle["probability_calibrated"],
            "calibration_method": bundle["calibration_method"],
            "score_semantics": bundle["score_semantics"],
            "model_version": bundle["model_version"],
            "config_hash": bundle["config_hash"],
            "artifact_size_bytes": bundle.get("artifact_size_bytes", 0),
            "trained_on_rows": bundle["trained_on_rows"],
            "trained_on_positives": bundle["trained_on_positives"],
            "trained_base_rate": bundle["trained_base_rate"],
            "trained_as_of_min": bundle["trained_as_of_min"],
            "trained_as_of_max": bundle["trained_as_of_max"],
            "trained_max_next_announce_date": bundle["trained_max_next_announce_date"],
            "selected_params": bundle["selected_params"],
            "feature_count": len(bundle["feature_names"]),
        },
        "primary": _strip_predictions_for_json(primary_wf),
        "secondary": _strip_predictions_for_json(secondary_wf) if secondary_wf is not None else None,
    }

    save_eval_json(eval_payload, eval_output_path)
    if report_path is not None:
        update_validation_report_marginability_section(
            report_path,
            eval_payload=eval_payload,
            audit_payload=audit_payload,
        )

    return eval_payload, bundle

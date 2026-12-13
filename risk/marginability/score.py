"""Point-in-time daily marginability scorer and dashboard bundle serializer (Phase 2 Task 4).

Strict invariants:
  - Uses strictly data dated `<= as_of` across OHLCV, disclosures, financials, and official lists
    by delegating feature construction to `risk.marginability.features.build_features`.
  - Excludes every stock already on the official non-marginable list at `as_of`
    (`ingestion.margin_lists.store.ineligible_at(..., as_of=as_of)`), as well as non-common
    securities and stocks listed `< min_listing_days` (180 days).
  - 100% deterministic & reproducible predictions and per-ticker `top_reasons` attributions
    computed directly against the trained model artifact (`models/marginability.joblib`).
  - All thresholds and counts (`top_n_scores`, `top_reasons_count`, `data_mode`) come from
    `config/marginability_model.yml`.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
import json
from pathlib import Path
import sys
from typing import Any

import joblib
import numpy as np
import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ingestion.full_market import (  # noqa: E402
    DEFAULT_UNIVERSE_HISTORY_PATH,
    load_universe_history,
)
from ingestion.margin_lists.store import (  # noqa: E402
    DEFAULT_LISTS_PATH,
    ineligible_at,
    load_lists,
)
from risk.marginability import load_marginability_config  # noqa: E402
from risk.marginability.features import build_features  # noqa: E402
from risk.marginability.labels import (  # noqa: E402
    _is_common_stock,
    _prepare_universe_records,
)
from risk.marginability.train import (  # noqa: E402
    DEFAULT_EVAL_PATH,
    DEFAULT_MODEL_PATH,
    MODEL_NAMES,
    prepare_feature_matrix,
)

SCORE_COLUMNS: list[str] = ["ticker", "exchange", "p_ineligible_next", "top_reasons"]


def _to_date(value: date | datetime | pd.Timestamp | str) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def load_model_bundle(model_path: Path | str = DEFAULT_MODEL_PATH) -> dict[str, Any]:
    """Load the serialized marginability model bundle from joblib."""
    loaded = joblib.load(Path(model_path))
    if not isinstance(loaded, dict) or "model" not in loaded or "feature_names" not in loaded:
        raise ValueError(f"Invalid marginability model bundle at {model_path}")
    return loaded


def _build_eligible_candidates(
    as_of: date,
    lists: pd.DataFrame,
    universe_history: pd.DataFrame,
    cfg: Mapping[str, Any],
) -> pd.DataFrame:
    """Return currently-eligible HOSE/HNX common stocks at `as_of` (excluding official non-marginable list)."""
    label_cfg = cfg.get("labels") or {}
    exchanges = [str(e).strip().upper() for e in (label_cfg.get("exchanges") or ("HOSE", "HNX"))]
    min_listing_days = int(label_cfg.get("min_listing_days", 180))

    uni_records = _prepare_universe_records(universe_history)
    rows: list[dict[str, Any]] = []

    for ex in exchanges:
        # Strict point-in-time official ineligible set (announce_date <= as_of)
        on_list = ineligible_at(lists, as_of=as_of, exchange=ex)

        active: dict[str, date | None] = {}
        for rec_ex, tk, vf, vt in uni_records:
            if rec_ex != ex:
                continue
            if vf is not None and vf > as_of:
                continue
            if vt is not None and vt < as_of:
                continue
            prev_vf = active.get(tk)
            if tk not in active or (vf is not None and (prev_vf is None or vf > prev_vf)):
                active[tk] = vf

        for tk in sorted(active):
            if tk in on_list:
                continue
            if not _is_common_stock(tk, label_cfg):
                continue
            vf = active[tk]
            if vf is not None and (as_of - vf).days < min_listing_days:
                continue
            rows.append({"as_of": as_of, "exchange": ex, "ticker": tk})

    if not rows:
        return pd.DataFrame(columns=["as_of", "exchange", "ticker"])
    return pd.DataFrame(rows, columns=["as_of", "exchange", "ticker"])


def _compute_occlusion_reasons(
    model: Any,
    X: pd.DataFrame,
    base_probs: np.ndarray,
    feature_names: list[str],
    feature_medians: Mapping[str, float],
    *,
    top_reasons_count: int,
) -> list[list[dict[str, Any]]]:
    """Compute deterministic per-ticker marginal feature contributions via median-baseline occlusion.

    For each ticker `i` and feature `j`, replaces `X[i, j]` with training median `m_j` and computes
    `contribution = P(y=1 | x_i) - P(y=1 | x_i with j := m_j)`. Positive contribution means feature
    `j` raises predicted ineligibility risk relative to a typical stock.
    """
    n_rows = len(X)
    n_feats = len(feature_names)
    if n_rows == 0 or n_feats == 0 or top_reasons_count <= 0:
        return [[] for _ in range(n_rows)]

    X_arr = X[feature_names].to_numpy(dtype=float, copy=True)
    medians = np.array([float(feature_medians.get(f, 0.0)) for f in feature_names], dtype=float)

    # Identify features that vary from their training median for at least one row
    active_feat_indices = [
        j for j in range(n_feats)
        if np.any(np.isfinite(X_arr[:, j]) & (X_arr[:, j] != medians[j]))
        or np.any(~np.isfinite(X_arr[:, j]))
    ]
    if not active_feat_indices:
        return [[] for _ in range(n_rows)]

    # Single batched predict_proba across all (feature_j, row_i) perturbations for speed
    blocks = []
    for j in active_feat_indices:
        blk = X_arr.copy()
        blk[:, j] = medians[j]
        blocks.append(blk)
    X_pert_df = pd.DataFrame(np.vstack(blocks), columns=feature_names)
    pert_probs = model.predict_proba(X_pert_df)[:, 1].reshape(len(active_feat_indices), n_rows)

    # contrib_mat[i, k] = base_probs[i] - pert_probs[k, i]
    contrib_mat = base_probs[None, :] - pert_probs  # shape (len(active_feat_indices), n_rows)

    reasons_out: list[list[dict[str, Any]]] = []
    for i in range(n_rows):
        pairs = [
            (feature_names[j], float(contrib_mat[k, i]))
            for k, j in enumerate(active_feat_indices)
        ]
        # Prefer non-zero contributions; tie-break alphabetically by feature name for determinism
        nonzero = [p for p in pairs if abs(p[1]) > 1e-9]
        ranked = sorted(nonzero or pairs, key=lambda item: (-abs(item[1]), item[0]))
        top_items = [
            {"feature": feat, "contribution": round(val, 6)}
            for feat, val in ranked[:top_reasons_count]
        ]
        reasons_out.append(top_items)
    return reasons_out


def score_today(
    as_of: date | datetime | pd.Timestamp | str,
    *,
    model_bundle: Mapping[str, Any] | None = None,
    model_path: Path | str = DEFAULT_MODEL_PATH,
    ohlcv: pd.DataFrame | None = None,
    delisted_ohlcv: pd.DataFrame | None = None,
    benchmark_ohlcv: pd.DataFrame | None = None,
    events: pd.DataFrame | None = None,
    financials: pd.DataFrame | None = None,
    lists: pd.DataFrame | None = None,
    universe_history: pd.DataFrame | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """Score all currently-eligible HOSE/HNX common stocks as of `as_of` for `p_ineligible_next`.

    Returns a DataFrame with columns `ticker, exchange, p_ineligible_next, top_reasons` sorted
    descending by `p_ineligible_next` (tie-break ascending `ticker`).
    """
    as_of_d = _to_date(as_of)
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    scoring_cfg = model_cfg.get("scoring") or {}
    top_reasons_count = int(scoring_cfg.get("top_reasons_count", 5))

    bundle = dict(model_bundle) if model_bundle is not None else load_model_bundle(model_path)
    model = bundle["model"]
    feature_names = list(bundle["feature_names"])
    feature_medians = dict(bundle.get("feature_medians") or {})

    lists_df = lists if lists is not None else load_lists(DEFAULT_LISTS_PATH)
    uni_df = (
        universe_history
        if universe_history is not None
        else load_universe_history(DEFAULT_UNIVERSE_HISTORY_PATH)
    )

    candidates = _build_eligible_candidates(as_of_d, lists_df, uni_df, model_cfg)
    if candidates.empty:
        return pd.DataFrame(columns=SCORE_COLUMNS)

    feats = build_features(
        candidates,
        ohlcv=ohlcv,
        delisted_ohlcv=delisted_ohlcv,
        benchmark_ohlcv=benchmark_ohlcv,
        events=events,
        financials=financials,
        lists=lists_df,
        universe_history=uni_df,
        cfg=model_cfg,
    )
    if feats.empty:
        return pd.DataFrame(columns=SCORE_COLUMNS)

    X, _ = prepare_feature_matrix(feats, model_cfg, feature_names=feature_names)
    probs = np.clip(model.predict_proba(X)[:, 1].astype(float), 0.0, 1.0)
    reasons = _compute_occlusion_reasons(
        model,
        X,
        probs,
        feature_names,
        feature_medians,
        top_reasons_count=top_reasons_count,
    )

    out = pd.DataFrame(
        {
            "ticker": feats["ticker"].astype(str).tolist(),
            "exchange": feats["exchange"].astype(str).tolist(),
            "p_ineligible_next": [round(float(p), 6) for p in probs],
            "top_reasons": reasons,
        },
        columns=SCORE_COLUMNS,
    )
    out = (
        out.sort_values(["p_ineligible_next", "ticker"], ascending=[False, True], kind="mergesort")
        .reset_index(drop=True)
    )
    return out


def _compact_eval_summary(eval_payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build compact, honest `eval_summary` dict for `dashboard_bundle.json`."""
    if not eval_payload or "primary" not in eval_payload:
        return {}
    primary = eval_payload["primary"]
    summ = primary.get("summary") or {}
    by_ex_raw = primary.get("by_exchange") or {}

    def _compact_models(models_map: Mapping[str, Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for m_name in MODEL_NAMES:
            if m_name not in models_map:
                continue
            ms = models_map[m_name]
            rows.append(
                {
                    "model": m_name,
                    "display_name": ms.get("display_name", m_name),
                    "macro_pr_auc": ms.get("macro_pr_auc"),
                    "pooled_pr_auc": ms.get("pooled_pr_auc"),
                    "macro_roc_auc": ms.get("macro_roc_auc"),
                    "pooled_roc_auc": ms.get("pooled_roc_auc"),
                    "macro_precision_at_k": ms.get("macro_precision_at_k"),
                    "macro_recall_at_k": ms.get("macro_recall_at_k"),
                    "lift_precision_at_k_vs_base": ms.get("lift_precision_at_k_vs_base"),
                    "pooled_brier_score": ms.get("pooled_brier_score"),
                }
            )
        return rows

    by_exchange: dict[str, dict[str, Any]] = {}
    for ex, es in sorted(by_ex_raw.items()):
        by_exchange[str(ex)] = {
            "folds_evaluated": es.get("folds_evaluated", 0),
            "folds_included": es.get("folds_included", 0),
            "folds_excluded_lt_min_positives": es.get("folds_excluded_lt_min_positives", 0),
            "test_rows": es.get("test_rows", 0),
            "test_positives": es.get("test_positives", 0),
            "base_rate": es.get("base_rate", 0.0),
            "models": _compact_models(es.get("models") or {}),
        }

    out: dict[str, Any] = {
        "target": primary.get("target", "newly_added_next"),
        "config_hash": eval_payload.get("config_hash", ""),
        "label_maturity_rule": eval_payload.get(
            "label_maturity_rule",
            "row.as_of < fold_as_of AND row.next_list_announce_date <= fold_as_of",
        ),
        "review_budget_top_k": summ.get("review_budget_top_k", 20),
        "folds_evaluated": summ.get("folds_evaluated", 0),
        "folds_included": summ.get("folds_included", 0),
        "folds_excluded_lt_min_positives": summ.get("folds_excluded_lt_min_positives", 0),
        "test_rows": summ.get("test_rows", 0),
        "test_positives": summ.get("test_positives", 0),
        "base_rate": summ.get("base_rate", 0.0),
        "included_base_rate": summ.get("included_base_rate", 0.0),
        "models": _compact_models(summ.get("models") or {}),
        "by_exchange": by_exchange,
    }

    secondary = eval_payload.get("secondary")
    if isinstance(secondary, Mapping) and (secondary.get("summary") or {}).get("folds_evaluated", 0) > 0:
        ss = secondary["summary"]
        out["secondary_removed_next"] = {
            "folds_evaluated": ss.get("folds_evaluated", 0),
            "folds_included": ss.get("folds_included", 0),
            "folds_excluded_lt_min_positives": ss.get("folds_excluded_lt_min_positives", 0),
            "test_rows": ss.get("test_rows", 0),
            "test_positives": ss.get("test_positives", 0),
            "base_rate": ss.get("base_rate", 0.0),
            "models": _compact_models(ss.get("models") or {}),
        }
    return out


def build_marginability_bundle_payload(
    as_of: date | datetime | pd.Timestamp | str,
    *,
    model_bundle: Mapping[str, Any] | None = None,
    model_path: Path | str = DEFAULT_MODEL_PATH,
    eval_payload: Mapping[str, Any] | None = None,
    eval_path: Path | str = DEFAULT_EVAL_PATH,
    ohlcv: pd.DataFrame | None = None,
    delisted_ohlcv: pd.DataFrame | None = None,
    benchmark_ohlcv: pd.DataFrame | None = None,
    events: pd.DataFrame | None = None,
    financials: pd.DataFrame | None = None,
    lists: pd.DataFrame | None = None,
    universe_history: pd.DataFrame | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the `marginability` key payload for `web/public/data/dashboard_bundle.json`.

    Schema:
      `{as_of, model_version, eval_summary, scores_top: [...top N by p], data_mode}`
    """
    as_of_d = _to_date(as_of)
    model_cfg = dict(cfg) if cfg is not None else load_marginability_config()
    scoring_cfg = model_cfg.get("scoring") or {}
    top_n = int(scoring_cfg.get("top_n_scores", 50))
    data_mode = str(scoring_cfg.get("data_mode", "full_market_live"))

    bundle = dict(model_bundle) if model_bundle is not None else load_model_bundle(model_path)
    if eval_payload is None:
        ep = Path(eval_path)
        eval_payload = json.loads(ep.read_text(encoding="utf-8")) if ep.exists() else {}

    scores_df = score_today(
        as_of_d,
        model_bundle=bundle,
        ohlcv=ohlcv,
        delisted_ohlcv=delisted_ohlcv,
        benchmark_ohlcv=benchmark_ohlcv,
        events=events,
        financials=financials,
        lists=lists,
        universe_history=universe_history,
        cfg=model_cfg,
    )

    top_df = scores_df.head(top_n)
    scores_top = [
        {
            "ticker": str(r["ticker"]),
            "exchange": str(r["exchange"]),
            "p_ineligible_next": round(float(r["p_ineligible_next"]), 6),
            "top_reasons": list(r["top_reasons"]),
        }
        for _, r in top_df.iterrows()
    ]

    return {
        "as_of": as_of_d.isoformat(),
        "model_version": str(bundle.get("model_version", model_cfg.get("model_version", "0.1.0"))),
        "eval_summary": _compact_eval_summary(eval_payload),
        "scores_top": scores_top,
        "data_mode": data_mode,
    }

"""CLI entrypoint for Phase 2 Task 3: walk-forward marginability training, baselines & report.

Usage:
  python scripts/train_marginability.py
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Sequence

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from risk.marginability.features import DEFAULT_FEATURES_PATH  # noqa: E402
from risk.marginability.labels import DEFAULT_AUDIT_PATH, DEFAULT_LABELS_PATH  # noqa: E402
from risk.marginability.train import (  # noqa: E402
    DEFAULT_EVAL_PATH,
    DEFAULT_MODEL_PATH,
    DEFAULT_VALIDATION_REPORT_PATH,
    MODEL_NAMES,
    run_training_pipeline,
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run walk-forward marginability training, baselines, model export, and report update."
    )
    parser.add_argument("--features", default=str(DEFAULT_FEATURES_PATH), help="Path to marginability_features.parquet")
    parser.add_argument("--labels", default=str(DEFAULT_LABELS_PATH), help="Path to marginability_labels.csv")
    parser.add_argument("--audit", default=str(DEFAULT_AUDIT_PATH), help="Path to marginability_audit.json")
    parser.add_argument("--model-out", default=str(DEFAULT_MODEL_PATH), help="Output joblib path (<= 5 MB)")
    parser.add_argument("--eval-out", default=str(DEFAULT_EVAL_PATH), help="Output evaluation JSON path")
    parser.add_argument("--report", default=str(DEFAULT_VALIDATION_REPORT_PATH), help="Validation report markdown path")
    parser.add_argument("--no-report", action="store_true", help="Skip updating docs/validation_report.md")
    parser.add_argument("--config", default=None, help="Optional path to marginability_model.yml")
    args = parser.parse_args(list(argv) if argv is not None else None)

    eval_payload, bundle = run_training_pipeline(
        features_path=args.features,
        labels_path=args.labels,
        audit_path=args.audit,
        model_output_path=args.model_out,
        eval_output_path=args.eval_out,
        report_path=None if args.no_report else args.report,
        config_path=args.config,
    )

    summ = eval_payload["primary"]["summary"]
    size_kb = bundle.get("artifact_size_bytes", 0) / 1024.0
    print(
        f"[OK] Walk-forward primary ({summ['folds_evaluated']} folds, {summ['folds_included']} included, "
        f"{summ['folds_excluded_lt_min_positives']} excluded <3 pos | {summ['test_rows']} rows, "
        f"{summ['test_positives']} pos, base_rate={summ['base_rate']:.4f})"
    )
    for m_name in MODEL_NAMES:
        ms = summ["models"][m_name]
        print(
            f"  {m_name:24s} | macro_PR={ms['macro_pr_auc']} | pooled_PR={ms['pooled_pr_auc']} | "
            f"macro_ROC={ms['macro_roc_auc']} | P@20={ms['macro_precision_at_k']} | "
            f"R@20={ms['macro_recall_at_k']} | Brier={ms['pooled_brier_score']}"
        )
    sel = eval_payload.get("model_selection") or {}
    fold_counts = summ.get("selected_family_counts") or {}
    print(
        f"[OK] Selected production model: {bundle.get('model_type')} "
        f"(scope={sel.get('selection_scope')}, decided_by={sel.get('decided_by')}, "
        f"fold_picks={fold_counts}, calibration={bundle.get('calibration_method')}, "
        f"semantics={bundle.get('score_semantics')})"
    )
    print(
        f"[OK] Saved model -> {args.model_out} ({size_kb:.1f} KB) | eval -> {args.eval_out}"
        + ("" if args.no_report else f" | report -> {args.report}")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

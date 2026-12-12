# Phase 2 — Marginability Model Implementation Plan

> **For agentic workers:** Executed by Antigravity CLI under Claude's review; Codex reviews.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Forecast which currently-marginable HOSE/HNX stocks the exchange will add to its next
official non-marginable list, validated walk-forward against the real lists, and score every stock
daily for the risk desk.

**Architecture:** A label builder and a feature builder that are strictly point-in-time
(`as_of = announce_date` of each official full list), a walk-forward trainer with baselines, and a
daily scorer. Everything config-driven (`config/marginability_model.yml`). Outputs feed
`docs/validation_report.md` (new section) and `web/public/data/dashboard_bundle.json`
(`marginability` key). UI panel `MLST` is Phase 3.

**Tech Stack:** Python, pandas, pyarrow, scikit-learn (LogisticRegression,
HistGradientBoostingClassifier) — add `lightgbm` only if HGB is clearly worse on validation.

**Spec:** `docs/superpowers/specs/2026-12-12-risk-desk-workflow-design.md` (6.2, 7a.1–7a.2)
**Evidence:** `docs/phase0/FEASIBILITY_REPORT.md` §5 (label choice and counts)

## Global Constraints

- CLAUDE.md invariants: zero look-ahead, no hard-coded weights/thresholds/hyper-parameters (config),
  honest numbers only (every number in docs/bundle from the run).
- Data inputs (all from Phase 1): `data/margin_ineligible_lists.csv` via
  `ingestion.margin_lists.store.ineligible_at`, `data/full_market/` via
  `ingestion.full_market.load_full_market`, `data/disclosure_events.csv` via
  `ingestion.disclosures.events_known_at`, `data/financials_pit.csv` (visible only from
  `public_date`), `data/full_market/universe_history.csv`, `data/delisted_ohlcv.csv.gz`.
- Primary label (Phase 0 recommendation): `newly_added_next` = stock eligible at list *t* (not on
  the list as known at *t*'s announce date), listed ≥ 6 months, common stock (no ETF), and present on
  the next full list of its exchange. Secondary task `removed_next` reported if positives ≥ 50.
- Walk-forward by list date: train on all decision dates strictly before *t*, test on *t*; never
  random splits. Minimum 4 training decision dates before the first test date.
- Report metrics on test folds only: PR-AUC, ROC-AUC, precision/recall at the desk budget
  (`review_budget_top_k`, default 20 per exchange per quarter, in config), Brier score, per-quarter
  table, and base rate.
- Missing price history (backfill in progress) is never filled: such (ticker, t) rows are dropped and
  counted in the report.

## Review Focus

1. A list announced after *t* leaking into features or into "eligible at *t*" → test with a fixture
   where the next list is visible one day early and must not change any feature.
2. Financial statement for quarter Q used before its `public_date` → test.
3. A ticker delisted between *t* and the next list (label undefined) → excluded and counted, not
   labelled 0.
4. Quarters with no full list on one exchange (HNX 2023Q1, 2024Q2) → the decision date is skipped
   for that exchange; the transition across the gap is not used as "next".
5. Class imbalance and tiny folds → metrics are reported per fold with positive counts; folds with
   < 3 positives are flagged and excluded from averages.

---

### Task 1: Point-in-time label builder

**Files:** Create `risk/marginability/labels.py`; Test `tests/test_marginability_labels.py`;
Create `config/marginability_model.yml`.

**Interfaces:**
- Produces: `decision_dates(lists: pd.DataFrame, exchange: str) -> list[date]` (announce dates of
  full lists, in order); `build_labels(lists, universe_history, delisted, as_of_dates) ->
  pd.DataFrame` with columns `as_of, exchange, ticker, eligible (bool), newly_added_next (0/1),
  removed_next (0/1|NA), next_list_announce_date, exclusion_reason`.

- [ ] Write failing tests for Review Focus 1, 3, 4 and for the label definition on a small fixture.
- [ ] Run → FAIL; implement; run → PASS.
- [ ] Run on real data; write `data/marginability_labels.csv` and counts per exchange/quarter into
  `data/marginability_audit.json`. Compare positive counts with Phase 0 §5 and explain any gap.

### Task 2: Point-in-time feature builder

**Files:** Create `risk/marginability/features.py`; Test `tests/test_marginability_features.py`.

**Interfaces:**
- Consumes: Task 1 frame; Phase 1 loaders above; existing factor functions in `risk/metrics.py`
  (reuse, no copy).
- Produces: `build_features(labels: pd.DataFrame) -> pd.DataFrame` keyed by `(as_of, exchange,
  ticker)` with: the six existing risk factors at *t*; ADTV, price level, free-float proxy if
  available; counts of each `event_type` in 90/180/365-day windows; latest status flags
  (warning/control/restriction/suspension) as of *t*; financials as of *t*: net income of last 1/2/4
  published quarters, consecutive loss quarters, revenue YoY; days since listing; currently on list
  of the other exchange (n/a → 0); previous-list membership history (times on list in last 8
  quarters).
- [ ] Failing tests: Review Focus 1 and 2; a feature never changes when rows dated after *t* are
  appended (property test on a random ticker sample).
- [ ] FAIL → implement → PASS. Write `data/marginability_features.parquet`.

### Task 3: Walk-forward training, baselines, report

**Files:** Create `risk/marginability/train.py`, `scripts/train_marginability.py`; Test
`tests/test_marginability_train.py`.

**Interfaces:**
- Produces: `walk_forward(features, labels, cfg) -> dict` with per-fold metrics and pooled test
  predictions; `train_final(features, labels, cfg) -> model bundle` saved to
  `models/marginability.joblib` (≤ 5 MB) with feature list and config hash.
- Baselines: (a) current tier rule (tier E or D at *t* ⇒ score 1, else 0, from existing scoring);
  (b) published-rule proxy: loss in latest published year or audit qualification or
  warning/control/restriction status ⇒ 1; (c) logistic regression on standardised features.
  Model: HistGradientBoosting with hyper-parameters from config, chosen on the training window only.
- [ ] Failing tests: folds are strictly chronological; metric functions on a tiny known example;
  Review Focus 5.
- [ ] FAIL → implement → PASS.
- [ ] Run for real; write `docs/validation_report.md` Section 6 "Marginability vs official lists"
  (per-exchange tables, per-quarter table, baselines vs model, base rate, excluded rows and why,
  limitations incl. HOSE history starting 2022) and `data/marginability_eval.json`.

### Task 4: Daily scorer and bundle

**Files:** Create `risk/marginability/score.py`; Modify `scripts/build_dashboard_data.py`,
`web/src/types/market.ts`; Test `tests/test_marginability_score.py`.

**Interfaces:**
- Produces: `score_today(as_of: date) -> pd.DataFrame` with `ticker, exchange, p_ineligible_next,
  top_reasons (list of {feature, contribution})`; bundle key `marginability` =
  `{as_of, model_version, eval_summary, scores_top: [...top 50 by p], data_mode}`.
- [ ] Failing test: scores for a fixed `as_of` are reproducible and use only data ≤ `as_of`;
  bundle contains no stock already on the official list at `as_of` among "newly added" scores.
- [ ] FAIL → implement → PASS; full `pytest -q`, web build, secret scan green.

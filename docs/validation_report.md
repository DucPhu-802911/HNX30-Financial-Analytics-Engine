# Walk-Forward Quantitative Validation Report

Every number in this report is computed deterministically from real historical multi-exchange OHLCV (`data/vn_market_ohlcv.csv.gz`, **VN100 (HOSE + HNX)**: **100** equities (70 HOSE + 30 HNX) + VNINDEX / VN30 / HNXINDEX, **2020-01-02** to **2026-12-18**, **1737** trading sessions). Zero look-ahead bias: every risk score, volatility, beta, liquidity metric and portfolio ranking at date `t` uses strictly data `<= t` (verified by `tests/test_lookahead.py`).

> **Data Mode (`ohlcv_live`)**: returns, volatility, `beta_120d` (HOSE vs VNINDEX, HNX vs HNXINDEX), drawdowns and 52-week levels use split/dividend-adjusted `adj_close`. Liquidity is REAL: ADTV = 20D mean of order-matched traded value (`value_vnd / 1e9`), Amihud = 20D mean of `|r| / max(value_bn, 0.01)`, volume spikes = volume / trailing 20D mean volume. Floor/ceiling closes use the RAW traded close against each stock's exchange band (HOSE +/-7% -> <= -6.5%, HNX +/-10% -> <= -9.5%).

## 1. Margin Risk Scorecard Evaluation (Strict Monthly Walk-Forward)

- **Evaluation Horizon**: Forward **20** trading days
- **Bad Event Definition**: Forward 20D adj_close drawdown <= -30% OR >= 3 consecutive exchange floor-limit closes (raw close <= -9.5% on HNX, raw close <= -6.5% on HOSE)
- **Flagging Policy**: Top **10%** highest-risk tickers per month (~10 of ~99 seasoned stocks)
- **Sample Size**: **78** monthly rebalance dates (2020-06-30 to 2026-11-19) | **7731** stock-months | **225** observed bad events (base rate **2.91%**)
- **Seasoning**: a stock enters the monthly ranking only after **120** printed sessions (causal per-ticker count)

| Model | Precision@Top-10% | Recall | Lift vs Random | Bad Events Caught | Flagged Stock-Months |
|---|---:|---:|---:|---:|---:|
| Margin Risk Scorecard (6-Factor) | 6.15% | 21.33% | 2.11x | 48 | 780 |
| Baseline 1: Volatility-Only (20D) | 6.79% | 23.56% | 2.33x | 53 | 780 |
| Baseline 2: Random Selection (Top 10%) | 2.91% | 10.09% | 1.00x | 23 | 780 |

### Breakdown by Exchange (Scorecard Top-10% flags)

| Exchange | Stock-Months | Bad Events | Base Rate | Flagged | Caught | Precision of Flags |
|---|---:|---:|---:|---:|---:|---:|
| HNX | 2308 | 80 | 3.47% | 515 | 34 | 6.60% |
| HOSE | 5423 | 145 | 2.67% | 265 | 14 | 5.28% |

### Empirical Findings & Interpretation

On `ohlcv_live` data the Volatility-Only (20D) baseline achieved higher short-horizon crash capture (Lift **2.33x**, Precision **6.79%**) than the 6-Factor Scorecard (Lift **2.11x**, Precision **6.15%**). Both models outperformed Random Selection (**1.00x**, base rate **2.91%**). 40% of the 6-factor score (`adtv_20d_inv` 25% + `amihud_20d` 15%) targets structural illiquidity: it deliberately penalizes thinly traded names (which drive margin haircuts and forced-sale slippage) even when their 20D realized volatility is moderate. A pure 20-day price-drawdown label does not reward that liquidity-lock risk, so this gap is an honest trade-off of the margin-policy objective, not a tuning artefact.

## 2. Synthetic Margin Loan Book Stress Test

Deterministic synthetic book (`seed=42`): **5000** accounts, **15030** positions, collateral **3933.76** bn VND, loans **1832.05** bn VND (avg LTV **46.57%**; call at **70.0%**, force-sell at **85.0%**). Positions carry their listing exchange so floor-lock depth follows each exchange band.

| Scenario | Avg Shock | Accounts Called | Force-Sell | Shortfall (bn VND) | Locked Collateral (bn VND) | Stressed Avg LTV |
|---|---:|---:|---:|---:|---:|---:|
| Broad Market -10% (3 Sessions) | -10.00% | 740 | 0 | 0.00 | 0.00 | 51.75% |
| Real Estate & Financials Floor Lock (3 Sessions) | -19.56% | 890 | 60 | 7.06 | 32.42 | 52.84% |
| 2022-2023 VN Market Crash Historical Replay | -36.55% | 2511 | 1547 | 247.78 | 716.07 | 71.55% |

- **Broad Market -10% (3 Sessions)**: Uniform -10% equity drop across all VN100 (HOSE + HNX) collateral over 3 liquid sessions.
- **Real Estate & Financials Floor Lock (3 Sessions)**: 3 consecutive floor-limit sessions with buyer evaporation on Real Estate & Financials collateral: HOSE -7%/day (-19.6%), HNX -10%/day (-27.1%).
- **2022-2023 VN Market Crash Historical Replay**: Historical replay applying each of 100 VN100 (HOSE + HNX) tickers' actual worst 20-session adj_close drawdown between 2022-01-01 and 2023-12-31 (universe avg -36.5%; worst: PDR -72.5%, NVL -71.8%, L14 -63.0%, DIG -61.4%, L18 -59.0%) with 2-day exchange floor-lock liquidity haircut.

## 3. Legacy Portfolio Strategies — Zero-Look-Ahead Walk-Forward Audit

The legacy `portfolio_manager.py` originally ranked stocks using full-sample / end-of-sample statistics. Below are the corrected, strictly causal monthly walk-forward results net of **25 bps** round-trip transaction costs (proportional to monthly rebalance turnover):

| Strategy (Strict Walk-Forward <= t-1) | Net CAGR | Annualized Sharpe | Max Drawdown |
|---|---:|---:|---:|
| Walk-Forward Momentum (12M, net) | 19.18% | 0.53 | -64.74% |
| Walk-Forward Low-Beta (net) | 30.67% | 1.16 | -15.28% |
| VN-Index Benchmark | 7.75% | 0.22 | -32.78% |

> **Liquidity caveat (Low-Beta)**: the audit is unconstrained by liquidity, and its most frequent holdings are: HGM (57/71 months, median 0.00 bn VND/day, zero-volume sessions 53.6%), KDC (57/71 months, median 44.48 bn VND/day, zero-volume sessions 0.0%), DP3 (48/71 months, median 0.25 bn VND/day, zero-volume sessions 6.3%), DHT (48/71 months, median 0.77 bn VND/day, zero-volume sessions 0.1%), CAP (32/71 months, median 0.67 bn VND/day, zero-volume sessions 0.4%). Stale prices of thinly traded names mechanically depress measured beta, so this Low-Beta result is NOT investable at margin-book scale; it is reported unfiltered for transparency. The Margin Risk Scorecard penalizes exactly these names through `adtv_20d_inv` / `amihud_20d` and the minimum-ADTV Tier E rule.

## 4. Data Quality: Corporate Actions, Exchange Transfers & OHLC Repairs

- **OHLC quarantine**: **127** CafeF rows failed the OHLC envelope / sanity checks and were repaired from the VNDirect fallback source (126 repaired); see `pipeline.quarantine_sample` in the dashboard bundle.
- **Raw moves beyond the stock's exchange band**: **418** sessions. These are never counted as floor/ceiling closes and never crash the pipeline:
  - `corporate_action` (**271**): raw close diverges from adj_close (ex-rights / stock-dividend dates); the band test uses the adjusted move instead.
  - `venue_band_or_transfer` (**142**): raw ~= adjusted move but wider than the CURRENT exchange band — the stock traded on UPCoM (+/-15%) or HNX (+/-10%) before transferring to HOSE. Most affected: SHB (39), VIX (27), BSI (13), LPB (13), VND (12), BCM (12), ACB (6), VCG (5).
  - `unadjusted_outlier` (**5**): single-session adjusted move beyond +/-15.5% (impossible under any VN band, i.e. a corporate action missing from adj_close): SHB 2020-02-04 (adj +25.9% vs raw -13.9%), MBS 2021-05-17 (adj +49.3% vs raw -19.4%), MWG 2021-08-30 (adj -32.8% vs raw -32.8%), DP3 2023-07-12 (adj +170.4% vs raw +8.2%), GMD 2026-10-07 (adj -30.5% vs raw -30.5%). The return is excluded (NaN) from volatility/beta/Amihud and the level index is carried flat, so it creates neither a fake crash nor a fake bad-event label.
- **Moves > 15% (raw close)**: **139** sessions, all classified above.

## 5. Survivorship Bias Study: Current Universe vs Current + Delisted (PIT)

To quantify survivorship bias without modifying the main dashboard universe, we ran the exact same point-in-time walk-forward pipeline (`data_mode=ohlcv_live`) on (a) the current **100**-ticker universe and (b) the combined **115**-ticker PIT universe adding **15** verified delisted/suspended HOSE/HNX/UPCoM tickers from `data/delisted_ohlcv.csv.gz` (AMD, ATG, BII, CDO, CLG, GAB, LCM, PVV, PVX, PXT, ROS, SDH, SGO, TGG, VIS). Strict point-in-time: each delisted ticker enters the cross-section on its first trading day and exits after its last active trading day (<= delisting_date); zero look-ahead.

### Side-by-Side Walk-Forward Headline Metrics

- **Current (Survivors Only)**: **7731** stock-months | **225** bad events (base rate **2.91%**)
- **Current + Delisted (PIT Combined)**: **8057** stock-months (+326) | **269** bad events (+44, base rate **3.34%**, +0.43 pp)

| Model | Current Prec@10% | Combined Prec@10% | Delta (pp) | Current Lift | Combined Lift | Current Caught | Combined Caught |
|---|---:|---:|---:|---:|---:|---:|---:|
| Margin Risk Scorecard (6-Factor) | 6.15% | 8.60% | +2.45 | 2.11x | 2.58x | 48 | 69 |
| Baseline 1: Volatility-Only (20D) | 6.79% | 7.73% | +0.94 | 2.33x | 2.32x | 53 | 62 |
| Baseline 2: Random Selection (Top 10%) | 2.91% | 3.34% | +0.43 | 1.00x | 1.00x | 23 | 27 |

### Delisted Cohort Capture & Pre-Delisting 60D / 120D Risk-Tier Ranking

- **Delisted cohort walk-forward stock-months**: **326** stock-months | **44** bad events (base rate **13.50%** vs current survivors **2.91%**)
- **Delisted bad-event capture**: Scorecard Top-10% caught **34/44** (77.3% recall); Vol-Only Top-10% caught **24/44** (54.5% recall); Risk Tiers D/E covered **40/44** (90.9% recall; Tier E 0%-margin alone covered **26/44**, **59.1%**).
- **Pre-delisting 60D / 120D tier averages across 15 delisted names**: avg peak-to-final drawdown **-58.75%** (median **-64.71%**); in the final **60D**, avg risk score **69.89**, rated Tier D/E on **92.4%** of sessions (Tier E **85.3%**), with **89.4%** of down-day return magnitude occurring while already rated Tier D/E on day `t-1` (strictly causal). Over the final **120D**, avg risk score **70.70**, rated Tier D/E on **93.4%** of sessions (causal drawdown capture **91.5%**). **93.3%** were in Tier D/E on their final trading day (**93.3%** in Tier E 0% margin; **93.3%** already in Tier D/E at T-60D).

| Ticker | Exch | PIT Window | Delist Date | Peak->Final DD | 60D Avg Score | 60D % D/E | 120D % D/E | 60D Causal DD Cap (D/E) | Final Tier |
|---|---|---|---|---:|---:|---:|---:|---:|---:|
| AMD | HOSE | 2020-01-02..2023-03-08 | 2023-05-31 | -89.2% | 74.8 | 100.0% | 100.0% | 100.0% | E |
| ATG | HOSE | 2020-01-02..2021-06-11 | 2021-06-11 | 0.0% | 45.4 | 100.0% | 100.0% | n/a | E |
| BII | HNX | 2020-01-02..2023-12-22 | 2023-12-22 | -98.3% | 81.6 | 100.0% | 100.0% | 100.0% | E |
| CDO | HOSE | 2020-01-02..2021-05-14 | 2021-05-14 | -43.9% | 83.9 | 100.0% | 100.0% | 100.0% | E |
| CLG | HOSE | 2020-01-02..2021-06-11 | 2021-06-11 | -70.1% | 51.8 | 100.0% | 100.0% | 100.0% | E |
| GAB | HOSE | 2020-01-02..2022-03-25 | 2023-07-11 | -0.2% | 44.9 | 100.0% | 100.0% | 100.0% | E |
| LCM | HOSE | 2020-01-02..2022-06-10 | 2022-06-10 | -70.9% | 87.0 | 100.0% | 100.0% | 100.0% | E |
| PVV | HNX | 2020-01-02..2021-05-14 | 2021-05-14 | -30.0% | 79.6 | 86.7% | 93.3% | 51.2% | E |
| PVX | HNX | 2020-01-02..2021-05-14 | 2021-05-14 | -32.3% | 58.1 | 0.0% | 37.5% | 0.0% | C |
| PXT | HOSE | 2020-01-02..2022-06-24 | 2022-06-24 | -60.4% | 75.3 | 100.0% | 94.2% | 100.0% | E |
| ROS | HOSE | 2020-01-02..2022-08-11 | 2022-09-05 | -84.4% | 82.9 | 100.0% | 75.8% | 100.0% | E |
| SDH | UPCoM | 2020-01-02..2022-07-22 | 2022-07-22 | -64.7% | 61.3 | 100.0% | 100.0% | 100.0% | E |
| SGO | UPCoM | 2020-01-02..2023-02-24 | 2023-02-24 | -80.8% | 70.3 | 100.0% | 100.0% | 100.0% | E |
| TGG | HOSE | 2020-01-02..2023-09-15 | 2023-12-18 | -96.8% | 88.5 | 100.0% | 100.0% | 100.0% | E |
| VIS | HOSE | 2020-01-02..2022-04-21 | 2022-05-23 | -59.2% | 63.0 | 100.0% | 100.0% | 100.0% | E |

> **Honest CafeF Coverage Caveat**: additional curated delisted/suspended names (`ART`, `FLC`, `HAI`, `KLF`) were queried from CafeF but excluded from the quantitative study because CafeF wiped their pre-delisting HOSE/HNX history after UPCoM migration and only serves frozen zero-volume post-suspension placeholder ticks (see `data/delisted_ohlcv_audit.json`). No prices are ever fabricated.

## 6. Marginability vs official lists

Walk-forward evaluation forecasting which currently-marginable HOSE + HNX common stocks will be **newly added** to the exchange's next quarterly official non-marginable securities list (`newly_added_next`, ground truth from official HOSE/HNX exchange lists — never self-generated).

- **Label & Eligibility**: Eligible common stock at decision announce date `t` (not on official list `announce_date <= t`, listed `>= 180` days, non-ETF, not delisted before next full list); `y = 1` if present on the next strictly adjacent quarterly full list.
- **Strict Walk-Forward, Label Maturity & Nested Selection**: Chronological folds by `(as_of, exchange)` with minimum `4` matured training decision dates prior to the first test fold. In fold `t`, a training row is usable **only if** `row.as_of < t` **and** `row.next_list_announce_date <= t` (preventing both within-exchange and cross-exchange future-label leakage). Both model family (`logistic_regression` vs `hist_gradient_boosting`) and HistGradientBoosting hyper-parameters are selected strictly inside each fold's matured training window via a nested chronological split obeying the same maturity rule, then scored out of sample on fold `t` (reported below as the headline **Selected Procedure** row). The production artifact family is selected by the exact same rule on the latest matured training window, never on outer test-fold metrics.
- **Test-Fold Coverage**: **38** test folds evaluated (**31** included in macro averages, **7** flagged & excluded for `< 3` positives; **4** initial warmup folds skipped before 4 matured training dates). Pooled test set: **10,645** stock-quarters, **328** newly-added positives (base rate **3.08%**; included-fold base rate **3.54%**). Per-fold nested family picks: **HGB: 23, LR: 15** (included folds: **HGB: 20, LR: 11**).
- **Desk Review Budget**: Top **20** ranked stocks per exchange per quarter (`review_budget_top_k=20`).
- **Production Artifact**: `models/marginability.joblib` (`model_type=hist_gradient_boosting`, selected on latest matured training window, `calibration=native_log_loss`, `score_semantics=calibrated_probability`, `model_version=0.1.0`, `84.8 KB` <= 5.0 MB limit, trained on **11,510** rows / **367** positives, `config_hash=0df77338da71`).

### Overall Walk-Forward Comparison (Test Folds Only)

| Model / Baseline | Macro PR-AUC | Pooled PR-AUC | Macro ROC-AUC | Pooled ROC-AUC | Macro P@20 | Lift@20 | Macro R@20 | Pooled Brier |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **Selected Procedure (Nested LR/HGB)** | 0.3134 | 0.1588 | 0.7981 | 0.7807 | 21.29% | 6.02x | 43.19% | 0.0291 |
| Baseline (a): Current Tier Rule (D/E) | 0.0428 | 0.0364 | 0.5672 | 0.5758 | 4.35% | 1.23x | 8.62% | 0.6076 |
| Baseline (b): Published-Rule Proxy | 0.0665 | 0.0347 | 0.5392 | 0.5165 | 5.30% | 1.50x | 14.36% | 0.0389 |
| Baseline (c): Logistic Regression (Fixed) | 0.3136 | 0.1733 | 0.8074 | 0.7757 | 21.77% | 6.15x | 43.58% | 0.0293 |
| Model: HistGradientBoosting (Fixed) | 0.2840 | 0.1708 | 0.8062 | 0.8011 | 21.45% | 6.06x | 41.93% | 0.0279 |

### Model Selection

Selection is governed by `config/marginability_model.yml` (`models.selection`): candidate ML models (`logistic_regression`, `hist_gradient_boosting`) are ranked strictly inside each fold's matured training window via the nested chronological split on **Macro PR-AUC** (`primary_metric=macro_pr_auc`), with a **0.0100** tie band broken by lowest **Pooled Brier** (`tie_breaker_metric=pooled_brier_score`). Across the **38** evaluated outer walk-forward folds (**31** included), nested training-window selection picked **HGB: 23, LR: 15** (included folds: **HGB: 20, LR: 11**), yielding headline **Selected Procedure** outer test metrics of Macro PR-AUC **0.3134**, Macro P@20 **21.29%**, Macro R@20 **43.19%**, and Pooled Brier **0.0291**. Applying the exact same rule to the latest matured training window (`2020-01-07..2026-07-09`, nested inner cutoff `2026-07-09`, **241** inner validation rows / **15** positives), Logistic Regression achieves inner Macro PR-AUC **0.5139** (inner Pooled Brier **0.0446**) versus HistGradientBoosting inner Macro PR-AUC **0.5611** (inner Pooled Brier **0.0462**). Because the inner Macro PR-AUC advantage (**0.0472**) exceeds the **0.0100** tie band, **HistGradientBoosting** (`hist_gradient_boosting`) wins on the primary criterion and is shipped as `models/marginability.joblib`. It uses native log-loss probabilities (`calibration_method=native_log_loss`); log-loss training alone does not guarantee empirical calibration. Outer walk-forward test folds are never used to select the production model family or HGB hyper-parameters.

### Per-Exchange Walk-Forward Results (HOSE vs HNX)

#### HNX — **19** test folds (**12** included, **7** excluded `< 3` pos; picked: **HGB: 12, LR: 7**) | **4,519** rows | **164** positives (base rate **3.63%**)

| Model / Baseline | Macro PR-AUC | Pooled PR-AUC | Macro ROC-AUC | Macro P@20 | Lift@20 | Macro R@20 | Pooled Brier |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Selected Procedure (Nested LR/HGB)** | 0.3318 | 0.1453 | 0.7572 | 26.25% | 4.89x | 36.31% | 0.0343 |
| Baseline (a): Current Tier Rule (D/E) | 0.0549 | 0.0377 | 0.5155 | 5.47% | 1.02x | 8.65% | 0.8066 |
| Baseline (b): Published-Rule Proxy | 0.0740 | 0.0390 | 0.5195 | 6.30% | 1.18x | 11.85% | 0.0405 |
| Baseline (c): Logistic Regression (Fixed) | 0.3477 | 0.1815 | 0.7830 | 28.75% | 5.36x | 39.55% | 0.0336 |
| Model: HistGradientBoosting (Fixed) | 0.3153 | 0.1731 | 0.7796 | 27.08% | 5.05x | 37.17% | 0.0329 |

#### HOSE — **19** test folds (**19** included, **0** excluded `< 3` pos; picked: **HGB: 11, LR: 8**) | **6,126** rows | **164** positives (base rate **2.68%**)

| Model / Baseline | Macro PR-AUC | Pooled PR-AUC | Macro ROC-AUC | Macro P@20 | Lift@20 | Macro R@20 | Pooled Brier |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Selected Procedure (Nested LR/HGB)** | 0.3018 | 0.1748 | 0.8238 | 18.16% | 6.78x | 47.53% | 0.0252 |
| Baseline (a): Current Tier Rule (D/E) | 0.0351 | 0.0344 | 0.5998 | 3.64% | 1.36x | 8.60% | 0.4608 |
| Baseline (b): Published-Rule Proxy | 0.0619 | 0.0321 | 0.5516 | 4.67% | 1.75x | 15.94% | 0.0377 |
| Baseline (c): Logistic Regression (Fixed) | 0.2921 | 0.1710 | 0.8228 | 17.37% | 6.49x | 46.13% | 0.0260 |
| Model: HistGradientBoosting (Fixed) | 0.2643 | 0.1744 | 0.8230 | 17.89% | 6.68x | 44.94% | 0.0242 |

### Calibration Reliability (Pooled Test Predictions: Selected Procedure (Nested LR/HGB))

| Bin | Prob Range | Count | Positives | Mean Pred Prob | Observed Rate |
|---:|---|---:|---:|---:|---:|
| 1 | [0.0000, 0.0038] | 2129 | 20 | 0.16% | 0.94% |
| 2 | [0.0038, 0.0070] | 2129 | 17 | 0.54% | 0.80% |
| 3 | [0.0070, 0.0113] | 2129 | 29 | 0.88% | 1.36% |
| 4 | [0.0113, 0.0232] | 2129 | 57 | 1.60% | 2.68% |
| 5 | [0.0232, 1.0000] | 2129 | 205 | 10.81% | 9.63% |

### Per-Quarter Walk-Forward Breakdown

| Exch | Quarter | As-Of | N | Pos | Base Rate | Avg Flag | Picked | Tier PR | Pub PR | LR PR | HGB PR | Sel PR | Sel P@20 | Sel R@20 |
|---|---|---|---:|---:|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| HNX | 2021Q1 | 2021-01-08 | 204 | 3 | 1.47% | INC | LR | 0.018 | 0.015 | 0.348 | 0.142 | 0.348 | 5.0% | 33.3% |
| HNX | 2021Q2 | 2021-04-08 | 229 | 1 | 0.44% | EXCL (<3 pos) | LR | 0.005 | 0.004 | 0.008 | 0.013 | 0.008 | 0.0% | 0.0% |
| HNX | 2021Q3 | 2021-07-08 | 241 | 16 | 6.64% | INC | HGB | 0.062 | 0.066 | 0.436 | 0.426 | 0.426 | 35.0% | 43.8% |
| HNX | 2021Q4 | 2021-10-08 | 232 | 2 | 0.86% | EXCL (<3 pos) | LR | 0.012 | 0.009 | 0.040 | 0.157 | 0.040 | 5.0% | 50.0% |
| HOSE | 2022Q1 | 2022-01-05 | 314 | 3 | 0.96% | INC | LR | 0.010 | 0.010 | 0.470 | 0.251 | 0.470 | 10.0% | 66.7% |
| HNX | 2022Q1 | 2022-01-08 | 235 | 3 | 1.28% | INC | HGB | 0.012 | 0.120 | 0.093 | 0.091 | 0.091 | 5.0% | 33.3% |
| HOSE | 2022Q2 | 2022-04-05 | 321 | 4 | 1.25% | INC | LR | 0.012 | 0.134 | 0.400 | 0.193 | 0.400 | 15.0% | 75.0% |
| HNX | 2022Q2 | 2022-04-14 | 257 | 3 | 1.17% | INC | HGB | 0.011 | 0.012 | 0.041 | 0.025 | 0.025 | 0.0% | 0.0% |
| HOSE | 2022Q3 | 2022-07-04 | 328 | 13 | 3.96% | INC | LR | 0.046 | 0.040 | 0.259 | 0.206 | 0.259 | 15.0% | 23.1% |
| HNX | 2022Q3 | 2022-07-07 | 260 | 27 | 10.38% | INC | LR | 0.101 | 0.104 | 0.344 | 0.357 | 0.344 | 35.0% | 25.9% |
| HOSE | 2022Q4 | 2022-10-04 | 326 | 3 | 0.92% | INC | HGB | 0.018 | 0.009 | 0.091 | 0.403 | 0.403 | 10.0% | 66.7% |
| HOSE | 2023Q1 | 2023-01-03 | 327 | 16 | 4.89% | INC | HGB | 0.059 | 0.049 | 0.362 | 0.358 | 0.358 | 45.0% | 56.2% |
| HOSE | 2023Q2 | 2023-04-05 | 320 | 10 | 3.12% | INC | HGB | 0.028 | 0.061 | 0.141 | 0.192 | 0.192 | 25.0% | 50.0% |
| HNX | 2023Q2 | 2023-04-06 | 250 | 4 | 1.60% | INC | HGB | 0.014 | 0.016 | 0.049 | 0.114 | 0.114 | 5.0% | 25.0% |
| HOSE | 2023Q3 | 2023-07-05 | 317 | 20 | 6.31% | INC | HGB | 0.074 | 0.063 | 0.394 | 0.370 | 0.370 | 35.0% | 35.0% |
| HNX | 2023Q3 | 2023-07-06 | 248 | 33 | 13.31% | INC | HGB | 0.133 | 0.159 | 0.613 | 0.505 | 0.505 | 55.0% | 33.3% |
| HOSE | 2023Q4 | 2023-10-04 | 306 | 3 | 0.98% | INC | LR | 0.022 | 0.010 | 0.099 | 0.067 | 0.099 | 5.0% | 33.3% |
| HNX | 2023Q4 | 2023-10-10 | 227 | 0 | 0.00% | EXCL (<3 pos) | LR | n/a | n/a | n/a | n/a | n/a | 0.0% | n/a |
| HOSE | 2024Q1 | 2024-01-03 | 306 | 12 | 3.92% | INC | HGB | 0.044 | 0.039 | 0.141 | 0.217 | 0.217 | 20.0% | 33.3% |
| HOSE | 2024Q2 | 2024-04-03 | 316 | 4 | 1.27% | INC | HGB | 0.019 | 0.259 | 0.103 | 0.071 | 0.071 | 5.0% | 25.0% |
| HOSE | 2024Q3 | 2024-07-03 | 319 | 20 | 6.27% | INC | HGB | 0.077 | 0.063 | 0.298 | 0.259 | 0.259 | 30.0% | 30.0% |
| HNX | 2024Q3 | 2024-07-05 | 239 | 23 | 9.62% | INC | HGB | 0.109 | 0.096 | 0.658 | 0.627 | 0.627 | 70.0% | 60.9% |
| HOSE | 2024Q4 | 2024-10-03 | 311 | 4 | 1.29% | INC | HGB | 0.019 | 0.131 | 0.359 | 0.443 | 0.443 | 10.0% | 50.0% |
| HNX | 2024Q4 | 2024-10-09 | 221 | 1 | 0.45% | EXCL (<3 pos) | HGB | 0.005 | 0.005 | 0.010 | 0.023 | 0.023 | 0.0% | 0.0% |
| HOSE | 2025Q1 | 2025-01-03 | 311 | 3 | 0.96% | INC | HGB | 0.009 | 0.054 | 0.618 | 0.448 | 0.448 | 15.0% | 100.0% |
| HNX | 2025Q1 | 2025-01-08 | 221 | 6 | 2.71% | INC | HGB | 0.032 | 0.027 | 0.344 | 0.269 | 0.269 | 15.0% | 50.0% |
| HOSE | 2025Q2 | 2025-04-03 | 326 | 3 | 0.92% | INC | LR | 0.012 | 0.009 | 0.035 | 0.019 | 0.035 | 5.0% | 33.3% |
| HNX | 2025Q2 | 2025-04-09 | 239 | 2 | 0.84% | EXCL (<3 pos) | HGB | 0.007 | 0.008 | 0.032 | 0.070 | 0.070 | 5.0% | 50.0% |
| HOSE | 2025Q3 | 2025-07-03 | 336 | 16 | 4.76% | INC | LR | 0.065 | 0.048 | 0.494 | 0.446 | 0.494 | 45.0% | 56.2% |
| HNX | 2025Q3 | 2025-07-09 | 245 | 14 | 5.71% | INC | HGB | 0.066 | 0.057 | 0.597 | 0.636 | 0.636 | 45.0% | 64.3% |
| HOSE | 2025Q4 | 2025-10-02 | 329 | 3 | 0.91% | INC | LR | 0.021 | 0.048 | 0.506 | 0.504 | 0.506 | 10.0% | 66.7% |
| HNX | 2025Q4 | 2025-10-10 | 240 | 1 | 0.42% | EXCL (<3 pos) | HGB | 0.005 | 0.004 | 0.006 | 0.008 | 0.008 | 0.0% | 0.0% |
| HOSE | 2026Q1 | 2026-01-07 | 330 | 8 | 2.42% | INC | HGB | 0.040 | 0.039 | 0.136 | 0.120 | 0.120 | 5.0% | 12.5% |
| HNX | 2026Q1 | 2026-01-09 | 241 | 2 | 0.83% | EXCL (<3 pos) | LR | 0.009 | 0.104 | 0.514 | 0.537 | 0.514 | 5.0% | 50.0% |
| HOSE | 2026Q2 | 2026-04-03 | 337 | 4 | 1.19% | INC | LR | 0.016 | 0.059 | 0.301 | 0.165 | 0.301 | 10.0% | 50.0% |
| HNX | 2026Q2 | 2026-04-09 | 249 | 8 | 3.21% | INC | HGB | 0.037 | 0.153 | 0.133 | 0.082 | 0.082 | 5.0% | 12.5% |
| HOSE | 2026Q3 | 2026-07-03 | 346 | 15 | 4.34% | INC | HGB | 0.078 | 0.050 | 0.343 | 0.289 | 0.289 | 30.0% | 40.0% |
| HNX | 2026Q3 | 2026-07-09 | 241 | 15 | 6.22% | INC | LR | 0.065 | 0.062 | 0.514 | 0.508 | 0.514 | 40.0% | 53.3% |

- **Per-fold nested family selection counts (all 38 folds)**: HGB: 23, LR: 15 (included 31 folds: HGB: 20, LR: 11).
- **Folds excluded from macro averages (`< 3` positives, count=7)**: HNX 2021Q2 (2021-04-08, 1 pos / 229 rows), HNX 2021Q4 (2021-10-08, 2 pos / 232 rows), HNX 2023Q4 (2023-10-10, 0 pos / 227 rows), HNX 2024Q4 (2024-10-09, 1 pos / 221 rows), HNX 2025Q2 (2025-04-09, 2 pos / 239 rows), HNX 2025Q4 (2025-10-10, 1 pos / 240 rows), HNX 2026Q1 (2026-01-09, 2 pos / 241 rows).
- **Warmup folds skipped (`< 4` matured training dates, count=4)**: HNX 2020Q1 (2020-01-07, 3 pos), HNX 2020Q2 (2020-04-01, 6 pos), HNX 2020Q3 (2020-07-06, 30 pos), HNX 2020Q4 (2020-10-07, 0 pos).

### Secondary Task: Removals from Official Non-Marginable List (`removed_next`)

Evaluated on currently-ineligible stocks (`eligible == False`) because kept positives exceed the configured `>= 50` viability gate: **38** test folds (**29** included, **9** excluded `< 3` pos; nested family picks: **HGB: 31, LR: 7**), **1,879** stock-quarters, **299** removals (base rate **15.91%**). Rule baselines are inverted (`1 - rule`, predicting recovery for non-distressed stocks).

| Model / Baseline | Macro PR-AUC | Pooled PR-AUC | Macro ROC-AUC | Macro P@20 | Macro R@20 | Pooled Brier |
|---|---:|---:|---:|---:|---:|---:|
| **Selected Procedure (Nested LR/HGB)** | 0.4446 | 0.2578 | 0.7285 | 31.38% | 71.08% | 0.1388 |
| Baseline (a): Current Tier Rule (D/E) | 0.2065 | 0.1605 | 0.4956 | 19.43% | 43.12% | 0.3129 |
| Baseline (b): Published-Rule Proxy | 0.2340 | 0.1806 | 0.5651 | 22.78% | 51.07% | 0.5184 |
| Baseline (c): Logistic Regression (Fixed) | 0.4443 | 0.2276 | 0.7202 | 30.34% | 68.67% | 0.1487 |
| Model: HistGradientBoosting (Fixed) | 0.4690 | 0.2880 | 0.7393 | 32.07% | 72.67% | 0.1341 |

### Excluded Rows, Missing History & Limitations

- **Label-stage exclusions** (out of **15,893** total candidate rows): `listing_lt_6m` (**203** newly listed stocks `< 180` days), `delisted_before_next_list` (**10** stocks exiting before the next full list — excluded rather than labelled 0), `non_common_stock` (**0**).
- **Skipped non-adjacent decision dates**: HNX missing-quarter gaps `2022-10-10, 2024-01-05` (no full list published in 2023Q1 or 2024Q2 — transitions across gaps are never used as 'next'); terminal quarters with no next list yet (`HOSE 2026-10-02`, `HNX 2026-10-08`).
- **Missing price history (never filled)**: **2,135** rows dropped across `data/marginability_features.parquet` (`HNX: 2,134`, `HOSE: 1`) — overwhelmingly 2018Q1–2019Q4 HNX quarters predating the 2020-01-02 full-market OHLCV backfill start. Retained: **13,758** feature rows (**11,510** primary eligible rows with **367** positives; **2,084** secondary rows with **323** removals).
- **HOSE History Starts 2022Q1**: Official HOSE quarterly non-marginable PDFs on `api.hsx.vn` begin `2022-01-05` (19 adjacent transitions through 2026Q3), whereas HNX spans `2020Q1–2026Q3` in the OHLCV window (23 adjacent transitions). Early HOSE folds (`2022Q1–2022Q4`) therefore rely primarily on HNX training history.
- **Partial Historical Disclosure Depth**: Vietcap IQ PIT financials (`public_date`) cover `2018Q1–2026Q3` and HOSE violation notices cover `2021-12+`, but HOSE issuer status/audit-opinion CMS history begins `2025-05-05` (Phase 0 §2). Pre-2025 status flags are sparse; daily archival accumulates going forward.
- **Universe Survivorship Caveat**: `universe_history.csv` covers the 711 currently-listed common stocks plus 15 verified `delisted_ohlcv` tickers; historical delisted/UPCoM-migrated names outside those two sets are absent.

## 7. Known Limitations & Survivorship Disclosure

1. **Survivorship Bias (Quantified in Section 5)**: the main dashboard universe remains today's 100 VN30 / HOSE mid-cap / HNX30 constituents backfilled to 2020-01-02. Section 5 quantifies the impact of adding 15 verified delisted/suspended tickers in a strict PIT study, and daily VN30/HNX30 constituents archiving (`data/constituents/YYYY-MM-DD.json`) tracks future rebalances going forward.
2. **Static Listing Venue**: `exchange` is the CURRENT venue. Sessions a stock spent on UPCoM/HNX before moving to HOSE are evaluated against the HOSE band, so genuine UPCoM/HNX-era floor closes are classified `venue_band_or_transfer` and excluded from floor streaks (conservative: fewer floors, never invented ones).
3. **Adjusted Price Precision**: adj_close is published with 2 decimals; for heavily adjusted early history this adds rounding noise to daily returns (raw close is unaffected and drives floor detection).
4. **Synthetic Loan Book**: stress exposures use a deterministic synthetic 5,000-account retail/HNW book (`seed=42`) because real client balances are confidential.

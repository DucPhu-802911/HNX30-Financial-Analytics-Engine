export type FunctionCode =
  | 'RISK'
  | 'SCR'
  | 'ALRT'
  | 'STRS'
  | 'BOOK'
  | 'DESK'
  | 'CALL'
  | 'AUDIT'
  | 'MEMO'
  | 'MLST'
  | 'BRF'
  | 'VAL'
  | 'PIPE'
  | 'SEC'
  | 'AI';
export type ThemeMode = 'classic' | 'dark';
export type RiskTier = 'A' | 'B' | 'C' | 'D' | 'E';
export type AlertSeverity = 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW';
export type WorkspacePreset = 'default' | 'broker' | 'compact';
export type SecuritySubTab = 'snapshot' | 'chart' | 'peers';
export type TimeframeKey = '1M' | '3M' | '6M' | 'YTD' | '1Y' | '3Y' | 'ALL';

export interface MetaWeights {
  vol_20d: number;
  adtv_20d_inv: number;
  amihud_20d: number;
  floor_streak: number;
  max_drawdown_250d: number;
  beta_120d: number;
}

export type ExchangeCode = 'HOSE' | 'HNX' | 'UPCoM' | string;
export type ExchangeFilter = 'ALL' | 'HOSE' | 'HNX';

export interface TickerDataMeta {
  /** e.g. "data/tickers/{ticker}.json", resolved against Vite's BASE_URL. */
  path_template: string;
  count: number;
  ohlcv_recent_days?: number;
  risk_history_days?: number;
}

export interface BundleMeta {
  project_name?: string;
  as_of_date: string;
  last_completed_session?: string;
  market_timezone?: string;
  market_close_cutoff?: string;
  generated_at: string;
  build_run_id?: string;
  universe_name: string;
  total_tickers: number;
  exchanges?: ExchangeCode[];
  tickers_by_exchange?: Record<string, number>;
  index_codes?: string[];
  /** Present on `ohlcv_live` bundles: per-ticker history is lazily fetched from these files. */
  ticker_data?: TickerDataMeta;
  ohlcv_recent_days?: number;
  date_range: {
    start: string;
    end: string;
    trading_days: number;
  };
  data_mode: string;
  data_mode_note: string;
  is_stale: boolean;
  weights: MetaWeights;
}

export interface MarketIndex {
  code: string;
  name: string;
  close: number;
  change_1d_pct: number;
  change_5d_pct: number;
  change_1m_pct: number;
  change_ytd_pct: number;
}

export interface MarketBreadth {
  advances: number;
  declines: number;
  unchanged: number;
  ceiling_count: number;
  floor_count: number;
  avg_risk_score: number;
  high_risk_count: number;
  tier_counts: Record<RiskTier, number>;
}

export interface MarketOverview {
  indices: MarketIndex[];
  breadth: MarketBreadth;
}

export interface SectorSummary {
  sector: string;
  ticker_count: number;
  change_1d_pct: number;
  change_5d_pct: number;
  change_1m_pct: number;
  avg_risk_score: number;
  avg_vol_20d: number;
  avg_margin_ratio: number;
  top_risk_ticker: string;
}

export interface FactorHeatmapCell {
  row: string;
  col: string;
  count: number;
  avg_change_1d_pct: number;
  avg_risk_score: number;
  tickers: string[];
}

export interface FactorHeatmap {
  rows: string[];
  cols: string[];
  cells: FactorHeatmapCell[];
}

export interface PctRanks {
  vol_20d: number;
  adtv_20d_inv: number;
  amihud_20d: number;
  floor_streak: number;
  max_drawdown_250d: number;
  beta_120d: number;
}

export interface ScorecardRow {
  ticker: string;
  company_name: string;
  exchange: ExchangeCode;
  /** VN30 | HOSE_MIDCAP | HNX30 (ohlcv_live bundles). */
  index_group?: string;
  /** Today's volume / 20D average volume (ohlcv_live). */
  vol_ratio_20d?: number | null;
  /** Close as % of the trailing 52-week high (ohlcv_live). */
  high_52w_pct?: number | null;
  is_52w_high?: boolean;
  is_52w_low?: boolean;
  sector: string;
  close: number;
  change_1d_pct: number;
  change_5d_pct: number;
  change_1m_pct: number;
  vol_20d: number;
  vol_60d: number;
  beta_120d: number;
  adtv_20d_bn_vnd: number;
  amihud_20d: number;
  days_to_liquidate: number;
  max_drawdown_250d: number;
  floor_streak: number;
  floor_days_60d: number;
  is_floor_close: boolean;
  is_ceiling_close: boolean;
  risk_score: number;
  prev_risk_score_5d: number;
  score_change_5d: number;
  risk_tier: RiskTier;
  prev_tier_5d: RiskTier;
  suggested_margin_ratio: number;
  reasons: string[];
  pct_ranks: PctRanks;
}

export interface RiskAlert {
  id: string;
  date: string;
  ticker: string;
  sector: string;
  alert_type: string;
  severity: AlertSeverity;
  title: string;
  value: number;
  threshold: number;
  metric_label: string;
}

export interface PricePoint {
  time: string;
  value: number;
}

export interface OhlcvBar {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

/** Contents of a lazily-fetched `data/tickers/<TICKER>.json` file. */
export interface TickerData {
  ticker: string;
  price_series: PricePoint[];
  ohlcv_recent: OhlcvBar[];
  risk_history: RiskHistoryPoint[];
}

export interface RiskHistoryPoint {
  time: string;
  risk_score: number;
  drawdown_pct: number;
  vol_20d: number;
}

export interface BookSummary {
  seed: number;
  total_accounts: number;
  total_positions: number;
  total_collateral_bn_vnd: number;
  total_loan_bn_vnd: number;
  avg_ltv_pct: number;
  call_threshold_ltv_pct: number;
  force_sell_threshold_ltv_pct: number;
  liquid_recovery_rate?: number;
  locked_recovery_rate?: number;
  /** HNX daily price band in % (config/risk_weights.yml); absent in older bundles. */
  hnx_price_band_pct?: number;
  hose_price_band_pct?: number;
  /** Exchange -> daily price band in % (HOSE 7, HNX 10, UPCoM 15). */
  price_bands_pct?: Record<string, number>;
  positions_by_exchange?: Record<string, number>;
  account_sample_size?: number;
}

export interface TopImpactedTicker {
  ticker: string;
  loan_exposure_bn_vnd: number;
  shortfall_bn_vnd: number;
  accounts_hit: number;
}

export interface StressScenario {
  id: string;
  name: string;
  description: string;
  shock_pct: number;
  floor_lock_days: number;
  target_sector: string;
  floor_drop_pct_by_exchange?: Record<string, number>;
  accounts_called: number;
  accounts_force_sell: number;
  shortfall_bn_vnd: number;
  locked_collateral_bn_vnd: number;
  /** Book-level loan / stressed collateral (server engine; absent in older bundles). */
  stressed_avg_ltv_pct?: number | null;
  top_impacted_tickers: TopImpactedTicker[];
  /** Per-ticker shock overrides in % (historical replays such as the 2022 crash). */
  ticker_shocks_pct?: Record<string, number> | null;
}

export interface LoanBookTicker {
  ticker: string;
  sector: string;
  exchange?: ExchangeCode;
  risk_tier: RiskTier;
  accounts_holding: number;
  collateral_bn_vnd: number;
  loan_bn_vnd: number;
  avg_ltv_pct: number;
  adtv_20d_bn_vnd: number;
  ltv_distribution: number[];
}

export interface AccountPosition {
  ticker: string;
  sector: string;
  exchange?: ExchangeCode;
  market_value_mn_vnd: number;
}

export interface AccountSample {
  account_id: string;
  positions: AccountPosition[];
  loan_mn_vnd: number;
  collateral_mn_vnd: number;
  ltv_pct: number;
}

export interface StressTestBundle {
  book_summary: BookSummary;
  scenarios: StressScenario[];
  loan_book_by_ticker: LoanBookTicker[];
  account_sample: AccountSample[];
}

export interface ValidationMethodology {
  horizon_days: number;
  bad_event_rule: string;
  top_k_pct: number;
  rebalance_freq: string;
  evaluation_periods: number;
  total_stock_months: number;
  total_bad_events: number;
}

export interface ValidationModelRow {
  model: string;
  precision_at_k_pct: number;
  recall_pct: number;
  lift_vs_random: number;
  bad_events_caught: number;
  flagged_count: number;
}

export interface ValidationMonthlyPoint {
  time: string;
  scorecard_precision: number;
  vol_precision: number;
  bad_event_rate: number;
}

export interface LegacyStrategyRow {
  name: string;
  cagr_pct: number;
  sharpe: number;
  max_drawdown_pct: number;
}

export interface ValidationExchangeRow {
  exchange: string;
  stock_months: number;
  bad_events: number;
  base_rate_pct: number;
  scorecard_flagged: number;
  scorecard_caught: number;
  scorecard_precision_pct: number;
}

export interface LowBetaHolding {
  ticker: string;
  months_held: number;
  median_value_bn_vnd: number;
  zero_volume_session_pct: number;
}

export interface ValidationBundle {
  methodology: ValidationMethodology;
  summary: ValidationModelRow[];
  by_exchange?: ValidationExchangeRow[];
  monthly_series: ValidationMonthlyPoint[];
  legacy_walkforward: {
    transaction_cost_bps: number;
    strategies: LegacyStrategyRow[];
    low_beta_top_holdings?: LowBetaHolding[];
    low_beta_months?: number;
  };
}

export interface MorningBrief {
  date: string;
  generated_at: string;
  status: string;
  headline: string;
  indices_summary: { code: string; close: number; change_pct: number }[];
  breadth: {
    advances: number;
    declines: number;
    unchanged: number;
    ceiling: number;
    floor: number;
  };
  top_sectors: { sector: string; change_pct: number }[];
  bottom_sectors: { sector: string; change_pct: number }[];
  top_turnover: { ticker: string; value_bn_vnd: number; change_pct: number }[];
  unusual_signals: { ticker: string; signal: string; detail: string }[];
  risk_alerts: { ticker: string; alert_type: string; detail: string }[];
  guarded_summary: {
    text: string;
    guard_passed: boolean;
    checked_numbers: string[];
    rejected_numbers: string[];
  };
  html: string;
}

export interface PipelineRun {
  run_id: string;
  date: string;
  step: string;
  rows_in: number | null;
  rows_out: number | null;
  rows_quarantined: number | null;
  duration_s: number | null;
  status: string;
}

export interface PipelineAuditMeta {
  available: boolean;
  source_file?: string;
  build_run_id?: string;
  generated_at_utc?: string;
  last_incremental_ran_at_utc?: string;
  symbols_requested?: number | null;
  symbols_kept?: number | null;
  rows_by_source?: Record<string, number>;
  rows_rejected?: number | null;
  rows_repaired_from_vndirect?: number | null;
  incremental_rejected_tickers?: number | null;
  incremental_status_counts?: Record<string, number>;
}

export interface QuarantineRecord {
  source_table: string;
  key: string;
  check_name: string;
  observed_value: string;
  run_date: string;
}

export interface BandAnomalies {
  band_breach_sessions: number;
  corporate_action: number;
  venue_band_or_transfer: number;
  unadjusted_outlier: number;
  transfer_tickers: Record<string, number>;
  outlier_abs_pct: number;
  raw_gt15?: number;
  quarantine_rows?: number;
  quarantine_repaired?: number;
}

export interface PipelineBundle {
  runs: PipelineRun[];
  band_anomalies?: BandAnomalies;
  quarantine_sample: QuarantineRecord[];
  audit?: PipelineAuditMeta;
  summary: {
    success_rate_pct: number | null;
    known_steps?: number;
    unknown_steps?: number;
    total_steps?: number;
    avg_duration_s: number | null;
    total_rows_processed: number;
    total_quarantined: number;
    total_repaired?: number;
  };
}

export interface BrokerMarginQuarterRow {
  quarter: string;
  total_loans_bn_vnd: number;
  total_loans_tn_vnd: number;
  broker_count: number;
  total_brokers?: number;
  matched_broker_count?: number;
  is_partial?: boolean;
  qoq_change_pct: number | null;
}

export interface BrokerMarginLatestRow {
  ticker: string;
  quarter: string;
  loans_bn_vnd: number;
  loans_tn_vnd: number;
  share_pct: number;
  qoq_change_pct: number | null;
  yoy_change_pct: number | null;
  source_url: string;
}

export interface BrokerMarginDebtBundle {
  metric_label: string;
  metric_field: string;
  source_note: string;
  latest_quarter: string;
  latest_total_tn_vnd: number;
  latest_total_bn_vnd: number;
  broker_count: number;
  latest_broker_count: number;
  latest_is_partial?: boolean;
  reported_label?: string;
  fetched_at: string;
  by_quarter: BrokerMarginQuarterRow[];
  per_broker_latest: BrokerMarginLatestRow[];
}

export interface SurvivorshipModelComparison {
  model: string;
  current_precision_pct: number;
  combined_precision_pct: number;
  delta_precision_pp: number;
  current_recall_pct: number;
  combined_recall_pct: number;
  delta_recall_pp: number;
  current_lift: number;
  combined_lift: number;
  delta_lift: number;
  current_caught: number;
  combined_caught: number;
  delta_caught: number;
  current_flagged: number;
  combined_flagged: number;
}

export interface PreDelistingWindowStats {
  window_days: number;
  sessions_scored: number;
  avg_risk_score: number | null;
  max_risk_score: number | null;
  final_risk_score: number | null;
  final_tier: RiskTier | null;
  tier_distribution: Record<RiskTier, number>;
  pct_days_tier_de: number;
  pct_days_tier_e: number;
  pct_days_top10_risk: number;
  window_return_pct: number | null;
  window_max_drawdown_pct: number | null;
  drawdown_captured_in_de_pct: number | null;
  drawdown_captured_in_e_pct: number | null;
}

export interface PreDelistingTickerStudy {
  ticker: string;
  exchange: ExchangeCode;
  first_trading_day: string;
  last_trading_day: string;
  delisting_date: string;
  sessions: number;
  peak_to_final_dd_pct: number;
  full_max_drawdown_pct: number;
  tier_at_t_minus_60: RiskTier | string;
  first_tier_de_days_before_final: number | null;
  window_60d: PreDelistingWindowStats;
  window_120d: PreDelistingWindowStats;
}

export interface SurvivorshipStudyBundle {
  data_mode: string;
  delisted_source: string;
  pit_rule: string;
  delisted_count: number;
  delisted_tickers: string[];
  excluded_catalog_tickers: Record<string, string>;
  headline_comparison: {
    current: {
      label: string;
      universe_tickers: number;
      evaluation_periods: number;
      total_stock_months: number;
      total_bad_events: number;
      base_rate_pct: number;
    };
    combined: {
      label: string;
      universe_tickers: number;
      evaluation_periods: number;
      total_stock_months: number;
      total_bad_events: number;
      base_rate_pct: number;
    };
    delta: {
      delisted_tickers_added: number;
      stock_months_added: number;
      bad_events_added: number;
      base_rate_delta_pp: number;
    };
    models: SurvivorshipModelComparison[];
  };
  delisted_cohort_walkforward: {
    stock_months: number;
    bad_events: number;
    base_rate_pct: number;
    scorecard_top10_flagged: number;
    scorecard_top10_caught: number;
    scorecard_top10_recall_pct: number;
    vol_top10_flagged: number;
    vol_top10_caught: number;
    vol_top10_recall_pct: number;
    tier_de_stock_months: number;
    tier_de_pct_of_stock_months: number;
    tier_de_bad_events_caught: number;
    tier_de_recall_pct: number;
    tier_e_stock_months: number;
    tier_e_bad_events_caught: number;
    tier_e_recall_pct: number;
  };
  pre_delisting_summary: {
    delisted_count: number;
    avg_peak_to_final_dd_pct: number | null;
    median_peak_to_final_dd_pct: number | null;
    window_60d_avg_risk_score: number | null;
    window_60d_avg_pct_days_tier_de: number | null;
    window_60d_avg_pct_days_tier_e: number | null;
    window_60d_avg_pct_days_top10: number | null;
    window_60d_avg_dd_captured_in_de_pct: number | null;
    window_120d_avg_risk_score: number | null;
    window_120d_avg_pct_days_tier_de: number | null;
    window_120d_avg_pct_days_tier_e: number | null;
    window_120d_avg_pct_days_top10: number | null;
    window_120d_avg_dd_captured_in_de_pct: number | null;
    pct_tickers_tier_de_at_final_day: number;
    pct_tickers_tier_e_at_final_day: number;
    pct_tickers_tier_de_at_t_minus_60: number;
  };
  pre_delisting_windows: PreDelistingTickerStudy[];
  combined_by_exchange?: ValidationExchangeRow[];
}

export interface MarginabilityReason {
  feature: string;
  contribution: number;
}

export interface MarginabilityScoreRow {
  ticker: string;
  exchange: ExchangeCode;
  p_ineligible_next: number;
  top_reasons: MarginabilityReason[];
}

export interface MarginabilityModelMetric {
  model: string;
  display_name: string;
  macro_pr_auc: number | null;
  pooled_pr_auc: number | null;
  macro_roc_auc: number | null;
  pooled_roc_auc: number | null;
  macro_precision_at_k: number | null;
  macro_recall_at_k: number | null;
  lift_precision_at_k_vs_base: number | null;
  pooled_brier_score: number | null;
}

export interface MarginabilityExchangeEval {
  folds_evaluated: number;
  folds_included: number;
  folds_excluded_lt_min_positives: number;
  test_rows: number;
  test_positives: number;
  base_rate: number;
  selected_family_counts?: Record<string, number>;
  selected_family_counts_included?: Record<string, number>;
  models: MarginabilityModelMetric[];
}

export interface MarginabilityInnerSplitMeta {
  available: boolean;
  inner_cutoff?: string;
  inner_train_rows?: number;
  inner_train_positives?: number;
  inner_train_decision_dates?: number;
  inner_train_max_as_of?: string;
  inner_train_max_next_announce_date?: string;
  inner_val_rows?: number;
  inner_val_positives?: number;
  inner_val_dates?: string[];
  outer_train_rows?: number;
  outer_train_positives?: number;
  outer_train_decision_dates?: number;
  outer_train_as_of_min?: string;
  outer_train_as_of_max?: string;
}

export interface MarginabilityModelSelection {
  selection_scope?: string;
  selected_model: string;
  selected_display_name: string;
  decided_by: string;
  primary_metric: string;
  tie_band: number;
  tie_breaker_metric: string;
  primary_margin: number | null;
  within_tie_band: string[];
  inner_split?: MarginabilityInnerSplitMeta;
  walk_forward_fold_counts?: Record<string, number>;
  walk_forward_included_fold_counts?: Record<string, number>;
}

export interface MarginabilityEvalSummary {
  target: string;
  config_hash: string;
  label_maturity_rule: string;
  selected_model?: string;
  probability_calibrated?: boolean;
  calibration_method?: string;
  score_semantics?: 'calibrated_probability' | 'uncalibrated_score' | string;
  model_selection?: MarginabilityModelSelection;
  selected_family_counts?: Record<string, number>;
  selected_family_counts_included?: Record<string, number>;
  review_budget_top_k: number;
  folds_evaluated: number;
  folds_included: number;
  folds_excluded_lt_min_positives: number;
  test_rows: number;
  test_positives: number;
  base_rate: number;
  included_base_rate: number;
  models: MarginabilityModelMetric[];
  by_exchange: Record<string, MarginabilityExchangeEval>;
  secondary_removed_next?: MarginabilityExchangeEval;
}

export interface MarginabilityBundle {
  as_of: string;
  model_version: string;
  eval_summary: MarginabilityEvalSummary;
  scores_top: MarginabilityScoreRow[];
  data_mode: string;
  /** Set when the builder withheld model output (e.g. labels announced after as_of). */
  unavailable_reason?: string;
}

export interface DashboardBundle {
  meta: BundleMeta;
  market_overview: MarketOverview;
  sectors: SectorSummary[];
  factor_heatmap: FactorHeatmap;
  scorecard: ScorecardRow[];
  alerts: RiskAlert[];
  /** ohlcv_live: index series only (tickers are lazy, see meta.ticker_data). Legacy: every series inline. */
  price_series: Record<string, PricePoint[]>;
  /** Legacy close-only bundles only; ohlcv_live bundles serve this per ticker. */
  ticker_risk_history?: Record<string, RiskHistoryPoint[]>;
  stress_test: StressTestBundle;
  validation: ValidationBundle;
  survivorship_study?: SurvivorshipStudyBundle | null;
  briefs: MorningBrief[];
  pipeline: PipelineBundle;
  broker_margin_debt?: BrokerMarginDebtBundle | null;
  marginability?: MarginabilityBundle | null;
}

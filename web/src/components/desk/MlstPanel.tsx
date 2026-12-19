import React, { useMemo, useState } from 'react';
import { AlertTriangle } from 'lucide-react';
import type {
  MarginabilityBundle,
  MarginabilityExchangeEval,
  MarginabilityModelMetric,
} from '../../types/market';

export interface MlstPanelProps {
  marginability: MarginabilityBundle | null | undefined;
  onSelectTicker?: (ticker: string) => void;
  /** Tickers the SEC view can show; others are listed without a link (SEC would show another stock). */
  secTickers?: ReadonlySet<string>;
}

type ExchangeFilter = 'ALL' | 'HOSE' | 'HNX';

const METRIC_COLUMNS: { key: keyof MarginabilityModelMetric; label: string; kind: 'auc' | 'pct' | 'x' | 'brier' }[] = [
  { key: 'macro_pr_auc', label: 'Macro PR-AUC', kind: 'auc' },
  { key: 'pooled_pr_auc', label: 'Pooled PR-AUC', kind: 'auc' },
  { key: 'macro_roc_auc', label: 'Macro ROC-AUC', kind: 'auc' },
  { key: 'macro_precision_at_k', label: 'Macro P@K', kind: 'pct' },
  { key: 'macro_recall_at_k', label: 'Macro R@K', kind: 'pct' },
  { key: 'lift_precision_at_k_vs_base', label: 'Lift@K', kind: 'x' },
  { key: 'pooled_brier_score', label: 'Pooled Brier', kind: 'brier' },
];

function fmt(v: number | null | undefined, kind: 'auc' | 'pct' | 'x' | 'brier'): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—';
  if (kind === 'pct') return `${(v * 100).toFixed(1)}%`;
  if (kind === 'x') return `${v.toFixed(2)}×`;
  if (kind === 'brier') return v.toFixed(4);
  return v.toFixed(3);
}

/** Best value per column (lower is better only for Brier), used to colour the winning cell. */
function bestByColumn(models: MarginabilityModelMetric[]): Partial<Record<keyof MarginabilityModelMetric, number>> {
  const best: Partial<Record<keyof MarginabilityModelMetric, number>> = {};
  for (const col of METRIC_COLUMNS) {
    const vals = models.map((m) => m[col.key]).filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
    if (vals.length) best[col.key] = col.kind === 'brier' ? Math.min(...vals) : Math.max(...vals);
  }
  return best;
}

const ModelTable: React.FC<{ models: MarginabilityModelMetric[]; highlight: string | null; k: number; testId?: string }> = ({
  models,
  highlight,
  k,
  testId,
}) => {
  const best = bestByColumn(models);
  return (
    <div className="desk-table-scroll">
      <table className="k-table k-table-dense mlst-table" data-testid={testId}>
        <thead>
          <tr>
            <th>Model / baseline</th>
            {METRIC_COLUMNS.map((c) => (
              <th key={c.key} className="right">
                {c.label.replace('@K', `@${k}`)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {models.map((m) => (
            <tr key={m.model} className={m.model === highlight ? 'mlst-selected-row' : undefined}>
              <td>{m.display_name}</td>
              {METRIC_COLUMNS.map((c) => {
                const v = m[c.key] as number | null;
                const isBest = typeof v === 'number' && best[c.key] === v;
                return (
                  <td key={c.key} className={`right num${isBest ? ' num-pos' : ''}`}>
                    {fmt(v, c.kind)}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
};

function exchangeSummary(ex: MarginabilityExchangeEval): string {
  return `${ex.folds_included}/${ex.folds_evaluated} folds · ${ex.test_positives}/${ex.test_rows} positives · base ${(ex.base_rate * 100).toFixed(2)}%`;
}

export const MlstPanel: React.FC<MlstPanelProps> = ({ marginability, onSelectTicker, secTickers }) => {
  const [exchange, setExchange] = useState<ExchangeFilter>('ALL');

  const rows = useMemo(() => {
    const top = Array.isArray(marginability?.scores_top) ? marginability!.scores_top : [];
    return top
      .filter((r) => exchange === 'ALL' || r.exchange === exchange)
      .slice()
      .sort((a, b) => b.p_ineligible_next - a.p_ineligible_next);
  }, [marginability, exchange]);

  // The builder publishes eval_summary={} / scores_top=[] when evaluation is missing or the model's
  // labels post-date as_of: validate the shape instead of crashing the whole desk grid.
  const evRaw = marginability?.eval_summary as Partial<MarginabilityBundle['eval_summary']> | undefined;
  const usable =
    marginability &&
    evRaw &&
    Array.isArray(evRaw.models) &&
    evRaw.models.length > 0 &&
    typeof evRaw.review_budget_top_k === 'number' &&
    Array.isArray(marginability.scores_top);
  if (!usable) {
    return (
      <div className="desk-offline-empty" data-testid="mlst-unavailable">
        <AlertTriangle size={18} />
        <div>
          <div style={{ fontWeight: 700 }}>Marginability model output unavailable</div>
          <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>
            {marginability?.unavailable_reason
              ? `Withheld: ${marginability.unavailable_reason}.`
              : 'The dashboard bundle has no usable marginability evaluation (model or evaluation not built).'}
          </div>
        </div>
      </div>
    );
  }

  const ev = marginability!.eval_summary;
  const calibrated = ev.score_semantics === 'calibrated_probability';
  const k = ev.review_budget_top_k;
  const headline = ev.models.find((m) => m.model === 'selected_procedure') ?? ev.models.find((m) => m.model === ev.selected_model) ?? null;
  const sel = ev.model_selection;
  const inner = sel?.inner_split;
  const semantics = ev.score_semantics === 'calibrated_probability' ? 'calibrated probability' : ev.score_semantics ?? 'score';

  return (
    <div className="desk-panel-stack mlst-panel" data-testid="mlst-panel">
      <div className="mlst-kpis">
        <div className="mlst-kpi">
          <span className="mlst-kpi-label">Selected model</span>
          <span className="mlst-kpi-value">{sel?.selected_display_name ?? ev.selected_model ?? '—'}</span>
          <span className="mlst-kpi-sub">
            {semantics}
            {ev.calibration_method ? ` · ${ev.calibration_method}` : ''}
          </span>
        </div>
        <div className="mlst-kpi">
          <span className="mlst-kpi-label">Macro PR-AUC</span>
          <span className="mlst-kpi-value num" data-testid="mlst-kpi-prauc">{fmt(headline?.macro_pr_auc, 'auc')}</span>
          <span className="mlst-kpi-sub">out-of-sample, selected procedure</span>
        </div>
        <div className="mlst-kpi">
          <span className="mlst-kpi-label">Macro P@{k}</span>
          <span className="mlst-kpi-value num" data-testid="mlst-kpi-pk">{fmt(headline?.macro_precision_at_k, 'pct')}</span>
          <span className="mlst-kpi-sub num">Lift@{k} {fmt(headline?.lift_precision_at_k_vs_base, 'x')}</span>
        </div>
        <div className="mlst-kpi">
          <span className="mlst-kpi-label">Walk-forward folds</span>
          <span className="mlst-kpi-value num">
            {ev.folds_included}/{ev.folds_evaluated}
          </span>
          <span className="mlst-kpi-sub num">base rate {(ev.base_rate * 100).toFixed(2)}%</span>
        </div>
      </div>

      <div className="desk-subpanel">
        <div className="desk-subpanel-header">Out-of-sample model vs baselines (top-{k} review budget)</div>
        <ModelTable models={ev.models} highlight="selected_procedure" k={k} testId="mlst-model-table" />
      </div>

      <div className="mlst-grid-2">
        {(['HOSE', 'HNX'] as const).map((exName) => {
          const ex = ev.by_exchange?.[exName];
          return (
            <div key={exName} className="desk-subpanel" data-testid={`mlst-exchange-${exName}`}>
              <div className="desk-subpanel-header">
                {exName} <span className="desk-meta-note num">{ex ? exchangeSummary(ex) : 'not evaluated'}</span>
              </div>
              {ex && <ModelTable models={ex.models} highlight="selected_procedure" k={k} />}
            </div>
          );
        })}
      </div>

      <div className="mlst-grid-2">
        {ev.secondary_removed_next && (
          <div className="desk-subpanel">
            <div className="desk-subpanel-header">
              Secondary target: removed next{' '}
              <span className="desk-meta-note num">{exchangeSummary(ev.secondary_removed_next)}</span>
            </div>
            <ModelTable models={ev.secondary_removed_next.models} highlight="selected_procedure" k={k} />
          </div>
        )}
        {inner?.available && (
          <div className="desk-subpanel" data-testid="mlst-inner-split">
            <div className="desk-subpanel-header">Model selection (inner split)</div>
            <div className="mlst-facts num">
              <span>Decided by {sel?.decided_by ?? '—'} on {sel?.primary_metric ?? '—'}</span>
              <span>Inner cutoff {inner.inner_cutoff ?? '—'}</span>
              <span>
                Train {inner.inner_train_rows ?? '—'} rows ({inner.inner_train_positives ?? '—'} positives) · validation{' '}
                {inner.inner_val_rows ?? '—'} rows ({inner.inner_val_positives ?? '—'} positives)
              </span>
              <span>Label maturity: {ev.label_maturity_rule}</span>
            </div>
          </div>
        )}
      </div>

      <div className="desk-subpanel">
        <div className="desk-subpanel-header">
          Top-{marginability!.scores_top.length} predicted ineligibility watchlist · as of {marginability!.as_of}
          <span className="desk-meta-note"> · model {marginability!.model_version} · {marginability!.data_mode}</span>
          <span className="mlst-filter">
            {(['ALL', 'HOSE', 'HNX'] as ExchangeFilter[]).map((f) => (
              <button
                key={f}
                type="button"
                className={`btn btn-xs${exchange === f ? ' active' : ''}`}
                aria-pressed={exchange === f}
                onClick={() => setExchange(f)}
              >
                {f}
              </button>
            ))}
          </span>
        </div>
        <div className="desk-table-scroll">
          <table className="k-table k-table-dense" data-testid="mlst-scores-table">
            <thead>
              <tr>
                <th>#</th>
                <th>Ticker</th>
                <th>Exch.</th>
                <th className="right">{calibrated ? 'P(ineligible next)' : 'Risk score (uncalibrated)'}</th>
                <th>Top contributions</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={`${r.exchange}:${r.ticker}`}>
                  <td className="num">{i + 1}</td>
                  <td>
                    {onSelectTicker && (!secTickers || secTickers.has(r.ticker)) ? (
                      <button type="button" className="desk-source-link mono" onClick={() => onSelectTicker(r.ticker)}>
                        {r.ticker}
                      </button>
                    ) : (
                      <span className="mono" title="Outside the SEC price universe (VN100)">
                        {r.ticker}
                      </span>
                    )}
                  </td>
                  <td>{r.exchange}</td>
                  <td className="right num">
                    {calibrated ? `${(r.p_ineligible_next * 100).toFixed(1)}%` : r.p_ineligible_next.toFixed(3)}
                  </td>
                  <td className="mlst-reasons">
                    {r.top_reasons.slice(0, 3).map((t) => (
                      <span key={t.feature} className="mono">
                        {t.feature} <span className="num">{t.contribution.toFixed(3)}</span>
                      </span>
                    ))}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
};

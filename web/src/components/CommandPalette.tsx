import React, { useEffect, useRef, useState } from 'react';
import { Command, defaultFilter } from 'cmdk';
import {
  Flame,
  Layers,
  Moon,
  RotateCcw,
  Search,
  Sun,
  Terminal,
} from 'lucide-react';
import {
  DashboardBundle,
  FunctionCode,
  ThemeMode,
} from '../types/market';
import { SignedPct, TierBadge } from './TickerBadges';

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  bundle: DashboardBundle;
  theme: ThemeMode;
  onNavigateFn: (fn: FunctionCode) => void;
  onSelectTicker: (ticker: string) => void;
  onSelectSector: (sector: string) => void;
  onToggleTheme: () => void;
  onResetGrid: () => void;
  onRunQuickStress: () => void;
}

const FUNCTIONS: { code: FunctionCode; title: string; desc: string }[] = [
  { code: 'RISK', title: "Today's Risk", desc: 'Multi-panel drag-and-drop risk workspace' },
  { code: 'SCR', title: 'Risk Scorecard', desc: 'Perspective-style sortable & groupable universe table' },
  { code: 'ALRT', title: 'Risk Alerts Center', desc: 'Tier downgrades, floor streaks, score spikes' },
  { code: 'STRS', title: 'Margin Stress Test', desc: 'Interactive 5,000-account margin shock simulator (HOSE ±7% / HNX ±10% bands)' },
  { code: 'BOOK', title: 'Loan Book Upload', desc: 'In-memory CSV margin book analyzer, LTV, concentration & 3-scenario stress test' },
  { code: 'DESK', title: 'Risk Desk Proposals', desc: 'Full-market ticker proposals, maker/checker decisions & batch approvals' },
  { code: 'CALL', title: 'Account Call List', desc: 'Approved-policy early-warning margin call & force-sell accounts' },
  { code: 'AUDIT', title: 'Desk Audit & History', desc: 'Immutable audit trail, versioned policy diffs & SHA-256 exports' },
  { code: 'MEMO', title: 'Daily Risk Memo', desc: 'Grounded Vietnamese daily memo with cited regulations, maker edit & checker approval' },
  { code: 'MLST', title: 'Marginability Model', desc: 'Phase 2 ineligibility model vs baselines, HOSE/HNX breakdown & top-50 watchlist' },
  { code: 'BRF', title: 'Morning Market Brief', desc: '7:30 AM daily brief archive & HTML email preview' },
  { code: 'VAL', title: 'Walk-Forward Validation', desc: 'Out-of-sample Precision@K, Lift & baseline comparison' },
  { code: 'PIPE', title: 'Pipeline Health & DQ', desc: 'Medallion runs & data quality quarantine log' },
  { code: 'SEC', title: 'Security Analysis', desc: 'OHLC candles + volume, 6-factor breakdown, drawdown & peer metrics' },
  { code: 'AI', title: 'AI Risk Analyst', desc: 'Grounded Gemini risk Q&A with numeric guard (offline synthesis on static hosts)' },
];

const FN_CODES = new Set<string>(FUNCTIONS.map((f) => f.code));

/**
 * Bloomberg/Koyfin-style ranking on top of cmdk's fuzzy scorer:
 *   1. exact function code (`STRS`, `SEC`)   -> pinned to the top, Enter jumps instantly
 *   2. exact ticker symbol (`SHS`)
 *   3. function-code / ticker prefix (`ST` -> STRS)
 *   4. cmdk default fuzzy score over the full item text
 * Item `value` strings start with "<CODE> " and carry `keywords` for descriptions.
 */
const terminalFilter = (value: string, search: string, keywords?: string[]): number => {
  const q = search.trim().toUpperCase();
  if (!q) return 1;
  const head = value.split(' ')[0].toUpperCase();
  if (head === q) return FN_CODES.has(head) ? 1 : 0.99;
  if (head.startsWith(q)) return FN_CODES.has(head) ? 0.97 : 0.95;
  // Drop cmdk's long tail of scattered-letter matches (`PDR` -> "DXP Doan Xa Port"): below 0.1 the
  // characters only line up across unrelated words.
  const fuzzy = defaultFilter(value, search, keywords);
  return fuzzy >= 0.1 ? fuzzy * 0.9 : 0;
};

export const CommandPalette: React.FC<CommandPaletteProps> = ({
  open,
  onClose,
  bundle,
  theme,
  onNavigateFn,
  onSelectTicker,
  onSelectSector,
  onToggleTheme,
  onResetGrid,
  onRunQuickStress,
}) => {
  const [search, setSearch] = useState('');
  const listRef = useRef<HTMLDivElement>(null);
  // Groups are re-ordered on every keystroke; start each result list at the top.
  useEffect(() => {
    if (listRef.current) listRef.current.scrollTop = 0;
  }, [search]);
  useEffect(() => {
    if (open) setSearch('');
  }, [open]);
  useEffect(() => {
    if (!open) return;
    // Capture phase + stopPropagation: Escape closes ONLY the palette, and does not also
    // restore a maximized grid panel listening on window in the bubble phase.
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [open, onClose]);

  if (!open) return null;

  const quickScenario = bundle.stress_test.scenarios[0];
  // cmdk 1.1 does not reliably reorder groups by best item score, so rank groups ourselves:
  // a query that is a ticker prefix (and not a function-code prefix) lists Securities first,
  // which also makes the ticker the default Enter target (`PDR` + Enter -> [SEC] PDR).
  const q = search.trim().toUpperCase();
  const tickerFirst =
    q.length > 0 &&
    !FUNCTIONS.some((f) => f.code.startsWith(q)) &&
    bundle.scorecard.some((r) => r.ticker.startsWith(q));

  return (
    <div
      className="cmdk-overlay"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="cmdk-dialog" role="dialog" aria-modal="true" aria-label="Command palette">
        <Command label="Command Palette" filter={terminalFilter} loop>
          <div className="cmdk-input-wrap">
            <Search size={15} style={{ color: '#7c879e' }} />
            <Command.Input
              autoFocus
              value={search}
              onValueChange={setSearch}
              className="cmdk-input"
              placeholder="Function code (RISK, DESK, CALL, AUDIT, MEMO, MLST, SCR…), ticker (SHS), or sector"
            />
            <span className="kbd-cap">ESC</span>
          </div>

          <Command.List ref={listRef}>
            <Command.Empty>No matching ticker, sector, or terminal function found.</Command.Empty>

            {tickerFirst ? (
              <>
            <Command.Group value="securities" heading={`Securities (${bundle.scorecard.length} tickers · ${bundle.meta.universe_name})`}>
              {bundle.scorecard.map((row) => (
                <Command.Item
                  key={row.ticker}
                  value={`${row.ticker} ${row.company_name} ${row.exchange} ${row.sector} Tier ${row.risk_tier}`}
                  onSelect={() => {
                    onSelectTicker(row.ticker);
                    onClose();
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                    <span className="mono" style={{ fontWeight: 700, width: 42, color: '#ffffff' }}>
                      {row.ticker}
                    </span>
                    <span
                      style={{
                        color: '#a1aab8',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                        maxWidth: 260,
                      }}
                    >
                      {row.company_name}
                    </span>
                    <span style={{ fontSize: 10, color: '#6b768e' }}>{row.sector}</span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
                    <TierBadge tier={row.risk_tier} />
                    <SignedPct value={row.change_1d_pct} />
                  </div>
                </Command.Item>
              ))}
            </Command.Group>

            <Command.Group heading="Terminal Functions" value="functions">
              {FUNCTIONS.map((f) => (
                <Command.Item
                  key={f.code}
                  value={`${f.code} ${f.title} ${f.desc}`}
                  onSelect={() => {
                    onNavigateFn(f.code);
                    onClose();
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 9 }}>
                    <Terminal size={13} style={{ color: '#8b93a7' }} />
                    <div>
                      <div style={{ fontWeight: 600 }}>{f.title}</div>
                      <div style={{ fontSize: 10.5, color: '#7c879e' }}>{f.desc}</div>
                    </div>
                  </div>
                  <span className="fn-code">{f.code}</span>
                </Command.Item>
              ))}
            </Command.Group>

              </>
            ) : (
              <>
            <Command.Group heading="Terminal Functions" value="functions">
              {FUNCTIONS.map((f) => (
                <Command.Item
                  key={f.code}
                  value={`${f.code} ${f.title} ${f.desc}`}
                  onSelect={() => {
                    onNavigateFn(f.code);
                    onClose();
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 9 }}>
                    <Terminal size={13} style={{ color: '#8b93a7' }} />
                    <div>
                      <div style={{ fontWeight: 600 }}>{f.title}</div>
                      <div style={{ fontSize: 10.5, color: '#7c879e' }}>{f.desc}</div>
                    </div>
                  </div>
                  <span className="fn-code">{f.code}</span>
                </Command.Item>
              ))}
            </Command.Group>

            <Command.Group value="securities" heading={`Securities (${bundle.scorecard.length} tickers · ${bundle.meta.universe_name})`}>
              {bundle.scorecard.map((row) => (
                <Command.Item
                  key={row.ticker}
                  value={`${row.ticker} ${row.company_name} ${row.exchange} ${row.sector} Tier ${row.risk_tier}`}
                  onSelect={() => {
                    onSelectTicker(row.ticker);
                    onClose();
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                    <span className="mono" style={{ fontWeight: 700, width: 42, color: '#ffffff' }}>
                      {row.ticker}
                    </span>
                    <span
                      style={{
                        color: '#a1aab8',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                        maxWidth: 260,
                      }}
                    >
                      {row.company_name}
                    </span>
                    <span style={{ fontSize: 10, color: '#6b768e' }}>{row.sector}</span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
                    <TierBadge tier={row.risk_tier} />
                    <SignedPct value={row.change_1d_pct} />
                  </div>
                </Command.Item>
              ))}
            </Command.Group>

              </>
            )}

            <Command.Group heading="ICB Sectors" value="sectors">
              {bundle.sectors.map((sec) => (
                <Command.Item
                  key={sec.sector}
                  value={`${sec.sector} ICB sector`}
                  keywords={['sector', sec.top_risk_ticker]}
                  onSelect={() => {
                    onSelectSector(sec.sector);
                    onClose();
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <Layers size={13} style={{ color: '#8b93a7' }} />
                    <span>{sec.sector}</span>
                    <span style={{ fontSize: 10.5, color: '#6b768e' }}>
                      ({sec.ticker_count} tickers · Top risk: {sec.top_risk_ticker})
                    </span>
                  </div>
                  <SignedPct value={sec.change_1d_pct} />
                </Command.Item>
              ))}
            </Command.Group>

            <Command.Group heading="Quick Actions" value="actions">
              <Command.Item
                value="THEME toggle dark terminal classic light"
                onSelect={() => {
                  onToggleTheme();
                  onClose();
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  {theme === 'classic' ? <Moon size={13} /> : <Sun size={13} />}
                  <span>
                    Switch to {theme === 'classic' ? 'Dark Terminal' : 'Koyfin Classic'} Theme
                  </span>
                </div>
                <span className="fn-code">THEME</span>
              </Command.Item>

              <Command.Item
                value="RESET layout grid default workspace"
                onSelect={() => {
                  onResetGrid();
                  onClose();
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <RotateCcw size={13} />
                  <span>Reset Today&apos;s Risk Grid Layout</span>
                </div>
                <span className="fn-code">RESET</span>
              </Command.Item>

              {quickScenario && (
                <Command.Item
                  value={`SHOCK run stress test ${quickScenario.name}`}
                  onSelect={() => {
                    onRunQuickStress();
                    onClose();
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <Flame size={13} />
                    <span>Run Stress Test: {quickScenario.name}</span>
                  </div>
                  <span className="fn-code">SHOCK</span>
                </Command.Item>
              )}
            </Command.Group>
          </Command.List>

          <div className="cmdk-footer">
            <span>↑↓ Navigate · ↵ Select · ESC Close</span>
            <span className="mono">VN MARKET RISK PLATFORM</span>
          </div>
        </Command>
      </div>
    </div>
  );
};

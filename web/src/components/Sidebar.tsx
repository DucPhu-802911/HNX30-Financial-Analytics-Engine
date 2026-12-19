import React from 'react';
import {
  Activity,
  Bell,
  ChevronRight,
  ClipboardCheck,
  Cpu,
  FileText,
  Flame,
  FolderUp,
  LayoutGrid,
  PhoneCall,
  RotateCcw,
  ScrollText,
  NotebookPen,
  ListChecks,
  ShieldCheck,
  Sparkle,
  Table2,
} from 'lucide-react';
import {
  FunctionCode,
  ScorecardRow,
  SecuritySubTab,
  WorkspacePreset,
} from '../types/market';
import { SignedPct, TierBadge } from './TickerBadges';

interface SidebarProps {
  collapsed: boolean;
  activeFn: FunctionCode;
  onNavigateFn: (fn: FunctionCode) => void;
  activePreset: WorkspacePreset;
  onSelectPreset: (preset: WorkspacePreset) => void;
  onResetGrid: () => void;
  scorecard: ScorecardRow[];
  selectedTicker: string;
  onSelectTicker: (ticker: string, subTab?: SecuritySubTab) => void;
  activeSecSubTab: SecuritySubTab;
  alertCount: number;
}

const NAV_ITEMS: { code: FunctionCode; label: string; icon: React.ReactNode }[] = [
  { code: 'RISK', label: "Today's Risk", icon: <LayoutGrid size={14} /> },
  { code: 'SCR', label: 'Risk Scorecard', icon: <Table2 size={14} /> },
  { code: 'ALRT', label: 'Risk Alerts', icon: <Bell size={14} /> },
  { code: 'STRS', label: 'Stress Test', icon: <Flame size={14} /> },
  { code: 'BOOK', label: 'Loan Book Upload', icon: <FolderUp size={14} /> },
  { code: 'DESK', label: 'Risk Desk', icon: <ClipboardCheck size={14} /> },
  { code: 'CALL', label: 'Call List', icon: <PhoneCall size={14} /> },
  { code: 'AUDIT', label: 'Desk Audit', icon: <ScrollText size={14} /> },
  { code: 'MEMO', label: 'Risk Memo', icon: <NotebookPen size={14} /> },
  { code: 'MLST', label: 'Marginability', icon: <ListChecks size={14} /> },
  { code: 'BRF', label: 'Morning Brief', icon: <FileText size={14} /> },
  { code: 'VAL', label: 'Validation', icon: <ShieldCheck size={14} /> },
  { code: 'PIPE', label: 'Pipeline Health', icon: <Cpu size={14} /> },
  { code: 'AI', label: 'AI Risk Analyst', icon: <Sparkle size={14} /> },
];

const PRESETS: { id: WorkspacePreset; label: string }[] = [
  { id: 'default', label: 'Risk Desk Default' },
  { id: 'broker', label: 'Morning Broker View' },
  { id: 'compact', label: 'Compact Monitor' },
];

export const Sidebar: React.FC<SidebarProps> = ({
  collapsed,
  activeFn,
  onNavigateFn,
  activePreset,
  onSelectPreset,
  onResetGrid,
  scorecard,
  selectedTicker,
  onSelectTicker,
  activeSecSubTab,
  alertCount,
}) => {
  const activeSecRow =
    scorecard.find((r) => r.ticker === selectedTicker) || scorecard[0] || null;

  return (
    <aside className={`sidebar ${collapsed ? 'collapsed' : ''}`}>
      <div>
        <div className="sidebar-section">
          {!collapsed && <div className="sidebar-heading"><span>Terminal Functions</span></div>}
          {NAV_ITEMS.map((item) => (
            <button
              key={item.code}
              type="button"
              className={`nav-item ${activeFn === item.code ? 'active' : ''}`}
              onClick={() => onNavigateFn(item.code)}
              title={`${item.label} [${item.code}]`}
              aria-label={collapsed ? `${item.label} (${item.code})` : undefined}
              aria-current={activeFn === item.code ? 'page' : undefined}
            >
              <span className="nav-item-left">
                {item.icon}
                {!collapsed && <span className="nav-item-label">{item.label}</span>}
              </span>
              {collapsed && item.code === 'ALRT' && alertCount > 0 && (
                <span className="nav-count-dot" aria-hidden="true" />
              )}
              {!collapsed && (
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                  {item.code === 'ALRT' && alertCount > 0 && (
                    <span className="nav-count">{alertCount}</span>
                  )}
                  <span className="fn-code">{item.code}</span>
                </span>
              )}
            </button>
          ))}
        </div>

        {!collapsed && (
          <div className="sidebar-section">
            <div className="sidebar-heading">
              <span>Workspaces</span>
              <button
                type="button"
                className="shell-icon-btn"
                style={{ height: 18, minWidth: 18, padding: '0 4px', fontSize: 9.5 }}
                onClick={onResetGrid}
                title="Reset Grid Layout"
              >
                <RotateCcw size={10} />
              </button>
            </div>
            {PRESETS.map((p) => (
              <button
                key={p.id}
                type="button"
                className={`nav-item ${activeFn === 'RISK' && activePreset === p.id ? 'active' : ''}`}
                onClick={() => onSelectPreset(p.id)}
              >
                <span className="nav-item-left">
                  <Activity size={12} style={{ opacity: 0.7 }} />
                  <span className="nav-item-label" style={{ fontSize: 11.5 }}>{p.label}</span>
                </span>
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Bottom-left Koyfin Security Analysis Box */}
      <div className="sidebar-section">
        {!collapsed ? (
          <>
            <div className="sidebar-heading">
              <span>Security Analysis</span>
              <span className="fn-code">SEC</span>
            </div>
            {activeSecRow && (
              <div className="security-box">
                <div className="security-select-row">
                  <select
                    className="security-select"
                    value={activeSecRow.ticker}
                    onChange={(e) => onSelectTicker(e.target.value, activeSecSubTab)}
                    aria-label="Select security"
                  >
                    {scorecard.map((row) => (
                      <option key={row.ticker} value={row.ticker}>
                        {row.ticker} — Tier {row.risk_tier} ({row.risk_score.toFixed(0)})
                      </option>
                    ))}
                  </select>
                </div>
                <div className="security-meta-name" title={activeSecRow.company_name}>
                  {activeSecRow.company_name}
                </div>
                <div className="security-meta-row">
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
                    <TierBadge tier={activeSecRow.risk_tier} />
                    <span className="mono" style={{ color: '#e5e7eb', fontWeight: 600 }}>
                      {activeSecRow.close.toFixed(2)}
                    </span>
                    <span className="mono" style={{ color: 'var(--shell-text-muted)', fontSize: 10 }}>
                      M {activeSecRow.suggested_margin_ratio}%
                    </span>
                  </span>
                  <SignedPct value={activeSecRow.change_1d_pct} />
                </div>
              </div>
            )}

            <button
              type="button"
              className={`sec-sublink ${activeFn === 'SEC' && activeSecSubTab === 'snapshot' ? 'active' : ''}`}
              onClick={() => onSelectTicker(selectedTicker, 'snapshot')}
            >
              <span>Risk Snapshot</span>
              <ChevronRight size={11} style={{ opacity: 0.5 }} />
            </button>
            <button
              type="button"
              className={`sec-sublink ${activeFn === 'SEC' && activeSecSubTab === 'chart' ? 'active' : ''}`}
              onClick={() => onSelectTicker(selectedTicker, 'chart')}
            >
              <span>Price &amp; Drawdown</span>
              <ChevronRight size={11} style={{ opacity: 0.5 }} />
            </button>
            <button
              type="button"
              className={`sec-sublink ${activeFn === 'SEC' && activeSecSubTab === 'peers' ? 'active' : ''}`}
              onClick={() => onSelectTicker(selectedTicker, 'peers')}
            >
              <span>Peer Metrics</span>
              <ChevronRight size={11} style={{ opacity: 0.5 }} />
            </button>
          </>
        ) : (
          <button
            type="button"
            className={`nav-item ${activeFn === 'SEC' ? 'active' : ''}`}
            onClick={() => onSelectTicker(selectedTicker, 'snapshot')}
            title={`Security Analysis: ${selectedTicker} [SEC]`}
          >
            <span className="fn-code">{selectedTicker}</span>
          </button>
        )}
      </div>
    </aside>
  );
};

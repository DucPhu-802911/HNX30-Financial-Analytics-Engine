import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Activity, AlertTriangle, RefreshCw } from 'lucide-react';
import {
  DashboardBundle,
  FunctionCode,
  SecuritySubTab,
  ThemeMode,
  WorkspacePreset,
} from './types/market';
import { TopBar } from './components/TopBar';
import { Sidebar } from './components/Sidebar';
import { CommandPalette } from './components/CommandPalette';
import { TodayRiskView } from './views/TodayRiskView';
import { ScorecardView } from './views/ScorecardView';
import { AlertsView } from './views/AlertsView';
import { StressTestView } from './views/StressTestView';
import { BookUploadView } from './views/BookUploadView';
import { BriefView } from './views/BriefView';
import { ValidationView } from './views/ValidationView';
import { PipelineView } from './views/PipelineView';
import { SecurityView } from './views/SecurityView';
import { AiAnalystView } from './views/AiAnalystView';
import { DeskWorkspaceView } from './views/DeskWorkspaceView';

const THEME_STORAGE_KEY = 'vn_risk_theme_v1';

export const App: React.FC = () => {
  const [bundle, setBundle] = useState<DashboardBundle | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  const [activeFn, setActiveFn] = useState<FunctionCode>('RISK');
  const [selectedTicker, setSelectedTicker] = useState<string>('SHS');
  const [secSubTab, setSecSubTab] = useState<SecuritySubTab>('snapshot');
  const [scorecardSectorFilter, setScorecardSectorFilter] = useState<string>('ALL');
  const [stressPresetId, setStressPresetId] = useState<string | null>(null);

  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(false);
  const [paletteOpen, setPaletteOpen] = useState<boolean>(false);
  const [gridLocked, setGridLocked] = useState<boolean>(true);
  const [workspacePreset, setWorkspacePreset] = useState<WorkspacePreset>('default');
  const [riskResetSignal, setRiskResetSignal] = useState<number>(0);
  const [deskResetSignal, setDeskResetSignal] = useState<number>(0);

  const [theme, setTheme] = useState<ThemeMode>(() => {
    try {
      const saved = localStorage.getItem(THEME_STORAGE_KEY);
      if (saved === 'dark' || saved === 'classic') return saved;
    } catch {
      // ignore
    }
    return 'classic';
  });

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // ignore
    }
  }, [theme]);

  const fetchBundle = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      // Resolve against Vite's base (not the current URL) so deep links like /risk/BVS still find the bundle.
      const bundleUrl = `${import.meta.env.BASE_URL}data/dashboard_bundle.json`;
      const res = await fetch(bundleUrl, { cache: 'no-cache' });
      if (!res.ok) {
        throw new Error(`HTTP ${res.status} while loading ${bundleUrl}`);
      }
      const data = (await res.json()) as DashboardBundle;
      setBundle(data);
      if (data.scorecard?.length > 0) {
        const sorted = [...data.scorecard].sort((a, b) => b.risk_score - a.risk_score);
        setSelectedTicker((prev) =>
          data.scorecard.some((r) => r.ticker === prev) ? prev : sorted[0].ticker
        );
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load dashboard data bundle.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchBundle();
  }, [fetchBundle]);

  // Global keyboard shortcuts: '/' or 'Ctrl+K' / 'Cmd+K' opens Command Palette
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((open) => !open);
        return;
      }
      if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        const tag = (e.target as HTMLElement | null)?.tagName;
        const isEditable =
          tag === 'INPUT' ||
          tag === 'TEXTAREA' ||
          tag === 'SELECT' ||
          (e.target as HTMLElement | null)?.isContentEditable;
        if (!isEditable) {
          e.preventDefault();
          setPaletteOpen(true);
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const handleNavigateFn = (fn: FunctionCode) => {
    if (fn === 'SCR') {
      setScorecardSectorFilter('ALL');
    }
    setActiveFn(fn);
  };

  const handleSelectTicker = (ticker: string, subTab: SecuritySubTab = 'snapshot') => {
    setSelectedTicker(ticker);
    setSecSubTab(subTab);
    setActiveFn('SEC');
  };

  const handleFilterSectorInScorecard = (sector: string) => {
    setScorecardSectorFilter(sector);
    setActiveFn('SCR');
  };

  const secTickers = useMemo(() => new Set((bundle?.scorecard ?? []).map((r) => r.ticker)), [bundle]);

  const isDeskView =
    activeFn === 'DESK' || activeFn === 'CALL' || activeFn === 'AUDIT' || activeFn === 'MEMO' || activeFn === 'MLST';

  const handleSelectPreset = (preset: WorkspacePreset) => {
    setWorkspacePreset(preset);
    setRiskResetSignal((n) => n + 1);
    setActiveFn('RISK');
  };

  const handleResetGrid = () => {
    if (isDeskView) {
      setDeskResetSignal((n) => n + 1);
    } else {
      setRiskResetSignal((n) => n + 1);
    }
  };

  const handleToggleTheme = () => {
    setTheme((prev) => (prev === 'classic' ? 'dark' : 'classic'));
  };

  const handleRunQuickStress = () => {
    setStressPresetId(bundle?.stress_test.scenarios[0]?.id ?? null);
    setActiveFn('STRS');
  };

  if (loading) {
    return (
      <div className="center-screen">
        <Activity size={26} style={{ color: '#a5b4cf' }} />
        <div className="mono" style={{ fontSize: 13, fontWeight: 600 }}>
          VN MARKET RISK PLATFORM · INITIALIZING WORKSPACE...
        </div>
        <div style={{ fontSize: 11.5, color: '#8b93a7' }}>
          Loading Gold-layer risk scorecard, price series &amp; stress book
        </div>
      </div>
    );
  }

  if (error || !bundle) {
    return (
      <div className="center-screen">
        <AlertTriangle size={28} style={{ color: '#f59e0b' }} />
        <div className="mono" style={{ fontSize: 13, fontWeight: 700 }}>
          DATA BUNDLE UNAVAILABLE
        </div>
        <div style={{ fontSize: 12, color: '#9ca3af', maxWidth: 460 }}>
          {error || 'Could not load ./data/dashboard_bundle.json.'}
          <br />
          Run <code>python scripts/build_dashboard_data.py</code> to generate the static market risk
          bundle into <code>web/public/data/dashboard_bundle.json</code>.
        </div>
        <button
          type="button"
          className="btn"
          style={{ marginTop: 6 }}
          onClick={fetchBundle}
        >
          <RefreshCw size={12} /> Retry Load
        </button>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <TopBar
        meta={bundle.meta}
        activeFn={activeFn}
        sidebarCollapsed={sidebarCollapsed}
        onToggleSidebar={() => setSidebarCollapsed((c) => !c)}
        onOpenPalette={() => setPaletteOpen(true)}
        theme={theme}
        onToggleTheme={handleToggleTheme}
        gridLocked={gridLocked}
        onToggleGridLock={() => setGridLocked((l) => !l)}
        onResetGrid={handleResetGrid}
        onNavigateFn={handleNavigateFn}
      />

      <div className="app-body">
        <Sidebar
          collapsed={sidebarCollapsed}
          activeFn={activeFn}
          onNavigateFn={handleNavigateFn}
          activePreset={workspacePreset}
          onSelectPreset={handleSelectPreset}
          onResetGrid={handleResetGrid}
          scorecard={bundle.scorecard}
          selectedTicker={selectedTicker}
          onSelectTicker={handleSelectTicker}
          activeSecSubTab={secSubTab}
          alertCount={bundle.alerts.length}
        />

        <main className="workspace-main">
          {activeFn === 'RISK' && (
            <TodayRiskView
              bundle={bundle}
              theme={theme}
              gridLocked={gridLocked}
              preset={workspacePreset}
              resetSignal={riskResetSignal}
              onNavigateFn={handleNavigateFn}
              onSelectTicker={handleSelectTicker}
              onFilterSectorInScorecard={handleFilterSectorInScorecard}
            />
          )}

          {activeFn === 'SCR' && (
            <ScorecardView
              bundle={bundle}
              initialSectorFilter={scorecardSectorFilter}
              onSelectTicker={handleSelectTicker}
            />
          )}

          {activeFn === 'ALRT' && (
            <AlertsView bundle={bundle} onSelectTicker={handleSelectTicker} />
          )}

          {activeFn === 'STRS' && (
            <StressTestView
              bundle={bundle}
              presetScenarioId={stressPresetId}
              onSelectTicker={handleSelectTicker}
            />
          )}

          {activeFn === 'BOOK' && (
            <BookUploadView bundle={bundle} onSelectTicker={handleSelectTicker} />
          )}

          {isDeskView && (
            <DeskWorkspaceView
              activePanel={activeFn}
              gridLocked={gridLocked}
              resetSignal={deskResetSignal}
              onSelectTicker={handleSelectTicker}
              marginability={bundle?.marginability ?? null}
              secTickers={secTickers}
            />
          )}

          {activeFn === 'BRF' && (
            <BriefView bundle={bundle} onSelectTicker={handleSelectTicker} />
          )}

          {activeFn === 'VAL' && <ValidationView bundle={bundle} theme={theme} />}

          {activeFn === 'PIPE' && <PipelineView bundle={bundle} />}

          {activeFn === 'AI' && <AiAnalystView bundle={bundle} onSelectTicker={handleSelectTicker} />}

          {activeFn === 'SEC' && (
            <SecurityView
              bundle={bundle}
              ticker={selectedTicker}
              subTab={secSubTab}
              theme={theme}
              onSelectTicker={handleSelectTicker}
              onChangeSubTab={setSecSubTab}
            />
          )}
        </main>
      </div>

      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        bundle={bundle}
        theme={theme}
        onNavigateFn={handleNavigateFn}
        onSelectTicker={handleSelectTicker}
        onSelectSector={handleFilterSectorInScorecard}
        onToggleTheme={handleToggleTheme}
        onResetGrid={handleResetGrid}
        onRunQuickStress={handleRunQuickStress}
      />
    </div>
  );
};

export default App;

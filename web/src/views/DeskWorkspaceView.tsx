import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Layouts, Responsive } from 'react-grid-layout';
import { AlertTriangle, RefreshCw } from 'lucide-react';
import { GridPanel } from '../components/GridPanel';
import { DeskLogin } from '../components/DeskLogin';
import { ProposalsPanel } from '../components/desk/ProposalsPanel';
import { CallListPanel } from '../components/desk/CallListPanel';
import { AuditPanel } from '../components/desk/AuditPanel';
import { MemoPanel } from '../components/desk/MemoPanel';
import { MlstPanel } from '../components/desk/MlstPanel';
import type { MarginabilityBundle } from '../types/market';
import type {
  DeskFunctionCode,
  DeskPanelId,
  DeskSession,
  ExportReceipt,
  PolicyVersionRow,
} from '../types/desk';
import { fetchDeskSession } from '../utils/deskApi';

const DESK_GRID_BREAKPOINTS = { lg: 960, md: 700, sm: 480, xs: 0 };
const DESK_GRID_COLS = { lg: 16, md: 10, sm: 6, xs: 4 };
const DESK_GRID_MARGIN: [number, number] = [8, 8];
const DESK_GRID_PADDING: [number, number] = [4, 4];

export const DESK_LAYOUT_STORAGE_KEY = 'vn_desk_layout_v2';
/** Pre-MEMO/MLST layout key: ignored (it has no slots for the new panels) and removed on first save. */
export const LEGACY_DESK_LAYOUT_STORAGE_KEY = 'vn_desk_layout_v1';

// Module-scoped tracker matching TodayRiskView so view re-mounts do not clobber persisted layouts.
let lastAppliedDeskResetSignal = 0;

export const DEFAULT_DESK_LAYOUTS: Layouts = {
  lg: [
    { i: 'proposals', x: 0, y: 0, w: 16, h: 12, minW: 6, minH: 6 },
    { i: 'calls', x: 0, y: 12, w: 9, h: 11, minW: 5, minH: 6 },
    { i: 'audit', x: 9, y: 12, w: 7, h: 11, minW: 5, minH: 6 },
    { i: 'memo', x: 0, y: 23, w: 9, h: 14, minW: 5, minH: 6 },
    { i: 'mlst', x: 9, y: 23, w: 7, h: 14, minW: 5, minH: 6 },
  ],
  md: [
    { i: 'proposals', x: 0, y: 0, w: 10, h: 12, minW: 5, minH: 6 },
    { i: 'calls', x: 0, y: 12, w: 10, h: 10, minW: 5, minH: 6 },
    { i: 'audit', x: 0, y: 22, w: 10, h: 10, minW: 5, minH: 6 },
    { i: 'memo', x: 0, y: 32, w: 10, h: 14, minW: 5, minH: 6 },
    { i: 'mlst', x: 0, y: 46, w: 10, h: 14, minW: 5, minH: 6 },
  ],
  sm: [
    { i: 'proposals', x: 0, y: 0, w: 6, h: 12, minW: 4, minH: 6 },
    { i: 'calls', x: 0, y: 12, w: 6, h: 10, minW: 4, minH: 6 },
    { i: 'audit', x: 0, y: 22, w: 6, h: 10, minW: 4, minH: 6 },
    { i: 'memo', x: 0, y: 32, w: 6, h: 14, minW: 4, minH: 6 },
    { i: 'mlst', x: 0, y: 46, w: 6, h: 14, minW: 4, minH: 6 },
  ],
  xs: [
    { i: 'proposals', x: 0, y: 0, w: 4, h: 12, minW: 4, minH: 6 },
    { i: 'calls', x: 0, y: 12, w: 4, h: 10, minW: 4, minH: 6 },
    { i: 'audit', x: 0, y: 22, w: 4, h: 10, minW: 4, minH: 6 },
    { i: 'memo', x: 0, y: 32, w: 4, h: 14, minW: 4, minH: 6 },
    { i: 'mlst', x: 0, y: 46, w: 4, h: 14, minW: 4, minH: 6 },
  ],
};

const DESK_PANEL_IDS = ['proposals', 'calls', 'audit', 'memo', 'mlst'];

/** A saved layout is used only if every breakpoint it has places all five panels. */
export function loadDeskLayouts(storage: Pick<Storage, 'getItem'> | null): Layouts {
  try {
    const saved = storage?.getItem(DESK_LAYOUT_STORAGE_KEY);
    if (!saved) return DEFAULT_DESK_LAYOUTS;
    const parsed = JSON.parse(saved) as Layouts;
    const ok =
      parsed &&
      typeof parsed === 'object' &&
      Object.values(parsed).every(
        (items) => Array.isArray(items) && DESK_PANEL_IDS.every((id) => items.some((it) => it && it.i === id))
      );
    return ok ? parsed : DEFAULT_DESK_LAYOUTS;
  } catch {
    return DEFAULT_DESK_LAYOUTS;
  }
}

function fnToPanelId(activePanel: DeskFunctionCode): DeskPanelId {
  if (activePanel === 'CALL') return 'calls';
  if (activePanel === 'AUDIT') return 'audit';
  if (activePanel === 'MEMO') return 'memo';
  if (activePanel === 'MLST') return 'mlst';
  return 'proposals';
}

export interface DeskWorkspaceViewProps {
  activePanel: DeskFunctionCode;
  gridLocked: boolean;
  resetSignal: number;
  onSelectTicker: (ticker: string) => void;
  marginability?: MarginabilityBundle | null;
  secTickers?: ReadonlySet<string>;
}

export const DeskWorkspaceView: React.FC<DeskWorkspaceViewProps> = ({
  activePanel,
  gridLocked,
  resetSignal,
  onSelectTicker,
  marginability = null,
  secTickers,
}) => {
  const [layouts, setLayouts] = useState<Layouts>(() => {
    try {
      return loadDeskLayouts(localStorage);
    } catch {
      return DEFAULT_DESK_LAYOUTS;
    }
  });

  const gridContainerRef = useRef<HTMLDivElement | null>(null);
  const [containerWidth, setContainerWidth] = useState<number>(0);

  useEffect(() => {
    const el = gridContainerRef.current;
    if (!el) return;
    const measure = () => {
      const w = Math.floor(el.getBoundingClientRect().width);
      if (w > 0) setContainerWidth((prev) => (prev === w ? prev : w));
    };
    measure();
    const ro = new ResizeObserver(() => measure());
    ro.observe(el);
    window.addEventListener('resize', measure);
    return () => {
      ro.disconnect();
      window.removeEventListener('resize', measure);
    };
  }, []);

  // Apply grid reset ONLY when the user explicitly triggers resetSignal
  useEffect(() => {
    if (resetSignal === lastAppliedDeskResetSignal) return;
    lastAppliedDeskResetSignal = resetSignal;
    setLayouts(DEFAULT_DESK_LAYOUTS);
    setMaximizedId(null);
    try {
      localStorage.setItem(DESK_LAYOUT_STORAGE_KEY, JSON.stringify(DEFAULT_DESK_LAYOUTS));
    } catch {
      // ignore
    }
  }, [resetSignal]);

  const [maximizedId, setMaximizedId] = useState<string | null>(null);
  const [session, setSession] = useState<DeskSession | null>(null);
  const [refreshToken, setRefreshToken] = useState<number>(0);
  const [callRefreshToken, setCallRefreshToken] = useState<number>(0);
  const [auditRefreshToken, setAuditRefreshToken] = useState<number>(0);
  const [sessionRetrySignal, setSessionRetrySignal] = useState<number>(0);
  const [rotationNotice, setRotationNotice] = useState<string | null>(null);
  const [sessionExports, setSessionExports] = useState<ExportReceipt[]>([]);
  const [policyIdByBatchId, setPolicyIdByBatchId] = useState<Record<string, string>>({});
  const [callMeta, setCallMeta] = useState<{
    snapshotId: string | null;
    policyId: string | null;
    policyVersion: number | null;
    status: 'ready' | 'recomputing';
  }>({
    snapshotId: null,
    policyId: null,
    policyVersion: null,
    status: 'ready',
  });

  const focusedPanelId = fnToPanelId(activePanel);

  // Scroll the focused panel into view when navigating between DESK / CALL / AUDIT
  useEffect(() => {
    const el = gridContainerRef.current?.querySelector(
      `[data-panel-id="${focusedPanelId}"]`
    ) as HTMLElement | null;
    if (el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }, [focusedPanelId, session?.workspaceId]);

  const handleLayoutChange = (_current: unknown, allLayouts: Layouts) => {
    setLayouts(allLayouts);
    try {
      localStorage.setItem(DESK_LAYOUT_STORAGE_KEY, JSON.stringify(allLayouts));
      localStorage.removeItem(LEGACY_DESK_LAYOUT_STORAGE_KEY);
    } catch {
      // ignore
    }
  };

  const toggleMaximize = useCallback((id: string) => {
    setMaximizedId((prev) => (prev === id ? null : id));
  }, []);

  const handleSessionChange = useCallback((next: DeskSession | null) => {
    setSession((prev) => {
      if (prev && next && prev.workspaceId !== next.workspaceId) {
        setSessionExports([]);
        setPolicyIdByBatchId({});
        setCallMeta({
          snapshotId: null,
          policyId: next.currentPolicyId,
          policyVersion: null,
          status: 'ready',
        });
        setRotationNotice(
          `Demo workspace rotated to generation ${next.generation ?? '?'} — prior draft selections cleared.`
        );
      }
      return next;
    });
    setRefreshToken((n) => n + 1);
  }, []);

  const handleDataChanged = useCallback(() => {
    setCallRefreshToken((n) => n + 1);
    setAuditRefreshToken((n) => n + 1);
  }, []);

  const handleBatchApproved = useCallback(
    (info: { batchId: string; policyId: string | null; policyVersion: number | null }) => {
      if (info.policyId) {
        setPolicyIdByBatchId((prev) => ({ ...prev, [info.batchId]: info.policyId! }));
      }
      setCallMeta((prev) => ({
        snapshotId: null,
        policyId: info.policyId ?? prev.policyId,
        policyVersion: info.policyVersion ?? prev.policyVersion,
        status: 'recomputing',
      }));
      // Immediately cancel any in-flight pre-approval /calls read before proposals reload completes.
      setCallRefreshToken((n) => n + 1);
      setAuditRefreshToken((n) => n + 1);
    },
    []
  );

  const handlePoliciesLoaded = useCallback((policies: PolicyVersionRow[]) => {
    setPolicyIdByBatchId((prev) => {
      const next = { ...prev };
      for (const p of policies) {
        if (p.batch_id) next[p.batch_id] = p.id;
      }
      return next;
    });
  }, []);

  const handleWorkspaceRetired = useCallback(
    async (activeWorkspaceId: string | null) => {
      try {
        const refreshed = await fetchDeskSession(session?.accessToken ?? null);
        const nextSession: DeskSession = {
          accessToken: session?.accessToken ?? null,
          refreshToken: session?.refreshToken ?? null,
          expiresAt: session?.expiresAt ?? null,
          actor: refreshed.actor,
          role: refreshed.role,
          workspaceId: refreshed.workspace_id || activeWorkspaceId || '',
          generation: refreshed.generation,
          currentPolicyId: refreshed.current_policy_id,
          demoLogin: refreshed.demo_login,
        };
        setSession(nextSession);
        setSessionExports([]);
        setPolicyIdByBatchId({});
        setCallMeta({
          snapshotId: null,
          policyId: nextSession.currentPolicyId,
          policyVersion: null,
          status: 'ready',
        });
        setRotationNotice(
          `Demo workspace rotated to generation ${nextSession.generation ?? '?'} — prior draft selections cleared.`
        );
        setRefreshToken((n) => n + 1);
      } catch {
        setRotationNotice(
          `Demo workspace generation retired${activeWorkspaceId ? ` (active: ${activeWorkspaceId.slice(0, 8)})` : ''}. Please refresh.`
        );
      }
    },
    [session?.accessToken, session?.refreshToken, session?.expiresAt]
  );

  const handleExportRegistered = useCallback((receipt: ExportReceipt) => {
    setSessionExports((prev) => {
      const exists = prev.some((e) => e.export_id === receipt.export_id);
      return exists ? prev : [receipt, ...prev];
    });
  }, []);

  const workspaceId = session?.workspaceId ?? '';

  const panelConfigs: {
    id: DeskPanelId;
    code: DeskFunctionCode;
    title: string;
    meta: React.ReactNode;
    content: React.ReactNode;
  }[] = [
    {
      id: 'proposals',
      code: 'DESK',
      title: 'DESK · Daily Margin Proposals & Maker/Checker Batches',
      meta: callMeta.policyVersion ? `Policy v${callMeta.policyVersion}` : 'Full HOSE/HNX',
      content: (
        <ProposalsPanel
          workspaceId={workspaceId}
          session={session}
          refreshToken={refreshToken}
          latestCallSnapshotId={callMeta.snapshotId}
          latestCallPolicyId={callMeta.policyId}
          latestCallStatus={callMeta.status}
          currentPolicyVersion={callMeta.policyVersion}
          policyIdByBatchId={policyIdByBatchId}
          onSelectTicker={onSelectTicker}
          onDataChanged={handleDataChanged}
          onBatchApproved={handleBatchApproved}
          onWorkspaceRetired={(activeId) => void handleWorkspaceRetired(activeId)}
          onExportRegistered={handleExportRegistered}
        />
      ),
    },
    {
      id: 'calls',
      code: 'CALL',
      title: 'CALL · Approved-Policy Account Early Warnings',
      meta:
        callMeta.status === 'recomputing'
          ? 'Recomputing (HTTP 202)'
          : callMeta.policyVersion
            ? `Approved Policy v${callMeta.policyVersion}`
            : 'Synthetic Book',
      content: (
        <CallListPanel
          workspaceId={workspaceId}
          session={session}
          refreshToken={refreshToken + callRefreshToken}
          onSnapshotLoaded={setCallMeta}
          onExportRegistered={handleExportRegistered}
          onWorkspaceRetired={(activeId) => void handleWorkspaceRetired(activeId)}
        />
      ),
    },
    {
      id: 'audit',
      code: 'AUDIT',
      title: 'AUDIT · Immutable Trail, Policy Diffs & Exports',
      meta: `${sessionExports.length} session export${sessionExports.length === 1 ? '' : 's'}`,
      content: (
        <AuditPanel
          workspaceId={workspaceId}
          session={session}
          refreshToken={refreshToken + auditRefreshToken}
          sessionExports={sessionExports}
          onPoliciesLoaded={handlePoliciesLoaded}
        />
      ),
    },
    {
      id: 'memo',
      code: 'MEMO',
      title: 'MEMO · Daily Risk Memo (grounded, cited)',
      meta: 'Deterministic template',
      content: (
        <MemoPanel
          workspaceId={workspaceId}
          session={session}
          refreshToken={refreshToken}
          onDataChanged={handleDataChanged}
          onWorkspaceRetired={(activeId) => void handleWorkspaceRetired(activeId)}
        />
      ),
    },
    {
      id: 'mlst',
      code: 'MLST',
      title: 'MLST · Marginability Model vs Baselines',
      meta: marginability ? `As of ${marginability.as_of}` : 'Unavailable',
      content: <MlstPanel marginability={marginability} onSelectTicker={onSelectTicker} secTickers={secTickers} />,
    },
  ];

  return (
    <div
      ref={gridContainerRef}
      className={`risk-grid-root desk-workspace-root ${gridLocked ? 'is-locked' : 'is-editing'}`}
      data-testid="desk-workspace-view"
    >
      <DeskLogin
        onSession={handleSessionChange}
        session={session}
        retrySignal={sessionRetrySignal}
      />

      {rotationNotice && (
        <div className="desk-alert-banner desk-alert-warn" style={{ margin: '6px 4px 2px' }} role="status">
          <AlertTriangle size={13} />
          <span>{rotationNotice}</span>
        </div>
      )}

      {!workspaceId ? (
        <div className="desk-offline-empty">
          <AlertTriangle size={18} />
          <div>
            <div style={{ fontWeight: 700 }}>Desk workflow backend unavailable</div>
            <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>
              Could not initialize an active demo workspace from <code>/api/desk/session</code>.
              No writes are permitted while offline.
            </div>
          </div>
          <button
            type="button"
            className="btn btn-xs"
            onClick={() => setSessionRetrySignal((n) => n + 1)}
          >
            <RefreshCw size={11} /> Retry
          </button>
        </div>
      ) : (
        containerWidth > 0 && (
          <Responsive
            className="layout"
            width={containerWidth - 8}
            layouts={layouts}
            breakpoints={DESK_GRID_BREAKPOINTS}
            cols={DESK_GRID_COLS}
            rowHeight={32}
            margin={DESK_GRID_MARGIN}
            containerPadding={DESK_GRID_PADDING}
            isDraggable={!gridLocked}
            isResizable={!gridLocked}
            draggableHandle=".panel-drag-handle"
            onLayoutChange={handleLayoutChange}
          >
            {panelConfigs.map((cfg) => {
              const isFocused = focusedPanelId === cfg.id;
              const isMax = maximizedId === cfg.id;
              return (
                <div
                  key={cfg.id}
                  data-panel-id={cfg.id}
                  data-focused-panel={isFocused ? 'true' : 'false'}
                  className={isFocused ? 'desk-panel-focused' : undefined}
                >
                  {/* Single GridPanel instance portals to document.body when maximized — never mounts a second copy */}
                  <GridPanel
                    key="panel"
                    id={cfg.id}
                    title={cfg.title}
                    meta={cfg.meta}
                    isLocked={gridLocked}
                    isMaximized={isMax}
                    onToggleMaximize={toggleMaximize}
                  >
                    {cfg.content}
                  </GridPanel>
                  {isMax && (
                    <div key="placeholder" className="panel-placeholder">
                      Maximized · press Esc to restore
                    </div>
                  )}
                </div>
              );
            })}
          </Responsive>
        )
      )}
    </div>
  );
};

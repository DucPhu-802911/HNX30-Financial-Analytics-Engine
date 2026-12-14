import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Download,
  Loader2,
  RefreshCw,
  ShieldAlert,
} from 'lucide-react';
import {
  type CallPageResponse,
  type CallRow,
  type DeskSession,
  type ExportReceipt,
  formatLtvExact,
  formatVnd,
} from '../../types/desk';
import {
  DeskApiError,
  downloadExportFile,
  fetchCalls,
  generateIdempotencyKey,
  registerCallExport,
} from '../../utils/deskApi';
import { mergeCallRows } from '../../utils/deskState';

export interface CallListPanelProps {
  workspaceId: string;
  session: DeskSession | null;
  refreshToken?: number;
  onSnapshotLoaded?: (info: {
    snapshotId: string | null;
    policyId: string | null;
    policyVersion: number | null;
    status: 'ready' | 'recomputing';
  }) => void;
  onExportRegistered?: (receipt: ExportReceipt) => void;
  onWorkspaceRetired?: (activeWorkspaceId: string | null) => void;
}

function statusSeverityRank(row: CallRow): number {
  if (row.status_stress === 'FORCE_SELL' || row.status_now === 'FORCE_SELL') return 0;
  if (row.status_stress === 'MARGIN_CALL' || row.status_now === 'MARGIN_CALL') return 1;
  return 2;
}

export const CallListPanel: React.FC<CallListPanelProps> = ({
  workspaceId,
  session,
  refreshToken = 0,
  onSnapshotLoaded,
  onExportRegistered,
  onWorkspaceRetired,
}) => {
  const [callPage, setCallPage] = useState<CallPageResponse | null>(null);
  const [rows, setRows] = useState<CallRow[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [exporting, setExporting] = useState<boolean>(false);
  const [downloadingFile, setDownloadingFile] = useState<string | null>(null);
  const [isStaleOffline, setIsStaleOffline] = useState<boolean>(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [latestCallExport, setLatestCallExport] = useState<ExportReceipt | null>(null);

  const idemKeyRef = useRef<Map<string, string>>(new Map());
  const onSnapshotLoadedRef = useRef(onSnapshotLoaded);
  onSnapshotLoadedRef.current = onSnapshotLoaded;
  const callPageRef = useRef<CallPageResponse | null>(callPage);
  callPageRef.current = callPage;
  const rowsRef = useRef<CallRow[]>(rows);
  rowsRef.current = rows;
  const prevWorkspaceRef = useRef<string>(workspaceId);
  const workspaceGenRef = useRef<string>(workspaceId);
  const requestGenRef = useRef<number>(0);
  const abortControllerRef = useRef<AbortController | null>(null);

  const loadCalls = useCallback(
    async (opts?: { append?: boolean; cursor?: string | null }) => {
      if (!workspaceId) return;
      abortControllerRef.current?.abort();
      const controller = new AbortController();
      abortControllerRef.current = controller;
      const reqGen = ++requestGenRef.current;
      const reqWorkspaceId = workspaceId;

      if (!opts?.append) setLoading(true);
      try {
        const data = await fetchCalls(
          reqWorkspaceId,
          { cursor: opts?.cursor ?? null, limit: 100 },
          session?.accessToken,
          controller.signal
        );
        if (
          controller.signal.aborted ||
          reqGen !== requestGenRef.current ||
          reqWorkspaceId !== workspaceGenRef.current ||
          data.workspace_id !== reqWorkspaceId
        ) {
          return;
        }
        let mergedRows: CallRow[];
        try {
          mergedRows = mergeCallRows(
            callPageRef.current,
            rowsRef.current,
            data,
            Boolean(opts?.append)
          );
        } catch (mergeErr) {
          if (reqGen !== requestGenRef.current || reqWorkspaceId !== workspaceGenRef.current) {
            return;
          }
          setErrorBanner(
            mergeErr instanceof Error
              ? mergeErr.message
              : 'Call snapshot changed while paging. Refresh to load the current policy.'
          );
          return;
        }
        setCallPage(data);
        setRows(mergedRows);
        setIsStaleOffline(false);
        setErrorBanner(null);
        onSnapshotLoadedRef.current?.({
          snapshotId: data.snapshot_id,
          policyId: data.policy_id,
          policyVersion: data.policy_version,
          status: data.status,
        });
      } catch (err) {
        if (
          controller.signal.aborted ||
          reqGen !== requestGenRef.current ||
          reqWorkspaceId !== workspaceGenRef.current
        ) {
          return;
        }
        const msg =
          err instanceof DeskApiError
            ? `Unable to load call list (${err.status}): ${err.message}`
            : 'Desk API offline — showing last known call list snapshot.';
        setErrorBanner(msg);
        setIsStaleOffline(true);
      } finally {
        if (reqGen === requestGenRef.current && reqWorkspaceId === workspaceGenRef.current) {
          setLoading(false);
        }
      }
    },
    [workspaceId, session?.accessToken]
  );

  useEffect(() => {
    workspaceGenRef.current = workspaceId;
    if (prevWorkspaceRef.current !== workspaceId) {
      prevWorkspaceRef.current = workspaceId;
      requestGenRef.current += 1;
      abortControllerRef.current?.abort();
      abortControllerRef.current = null;
      callPageRef.current = null;
      rowsRef.current = [];
      setLatestCallExport(null);
      setCallPage(null);
      setRows([]);
      setErrorBanner(null);
      setIsStaleOffline(false);
      idemKeyRef.current.clear();
    }
  }, [workspaceId]);

  useEffect(() => {
    return () => {
      requestGenRef.current += 1;
      abortControllerRef.current?.abort();
      abortControllerRef.current = null;
    };
  }, []);

  useEffect(() => {
    void loadCalls();
  }, [loadCalls, refreshToken]);

  // Poll gently while the server reports HTTP 202 recomputing
  useEffect(() => {
    if (callPage?.status !== 'recomputing') return;
    const timer = window.setInterval(() => {
      void loadCalls();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [callPage?.status, loadCalls]);

  const { pricedRows, missingRows } = useMemo(() => {
    const ok: CallRow[] = [];
    const missing: CallRow[] = [];
    for (const r of rows) {
      if (r.data_quality === 'DATA_MISSING' || r.status_stress === 'DATA_MISSING') {
        missing.push(r);
      } else {
        ok.push(r);
      }
    }
    ok.sort((a, b) => {
      if (b.shortfall_vnd !== a.shortfall_vnd) return b.shortfall_vnd - a.shortfall_vnd;
      const rankDiff = statusSeverityRank(a) - statusSeverityRank(b);
      if (rankDiff !== 0) return rankDiff;
      return a.account_id.localeCompare(b.account_id);
    });
    missing.sort((a, b) => a.account_id.localeCompare(b.account_id));
    return { pricedRows: ok, missingRows: missing };
  }, [rows]);

  const handleExportCallList = async () => {
    if (!callPage || callPage.status !== 'ready' || !callPage.snapshot_id || isStaleOffline) return;
    const fp = `call-export:${workspaceId}:${callPage.snapshot_id}`;
    const existing = idemKeyRef.current.get(fp);
    const idemKey = existing ?? generateIdempotencyKey();
    idemKeyRef.current.set(fp, idemKey);

    setExporting(true);
    setErrorBanner(null);
    try {
      const receipt = await registerCallExport(
        workspaceId,
        callPage.snapshot_id,
        session?.accessToken ?? null,
        idemKey
      );
      idemKeyRef.current.delete(fp);
      setLatestCallExport(receipt);
      onExportRegistered?.(receipt);
    } catch (err) {
      if (err instanceof DeskApiError) {
        if (err.status === 409 && err.code === 'workspace_retired') {
          onWorkspaceRetired?.(err.activeWorkspaceId);
          return;
        }
        setErrorBanner(`Call export failed (${err.status}): ${err.message}`);
      } else {
        setErrorBanner('Unable to register operational call export.');
      }
    } finally {
      setExporting(false);
    }
  };

  const handleDownloadFile = async (exportId: string, filename: string) => {
    setDownloadingFile(filename);
    setErrorBanner(null);
    try {
      await downloadExportFile(workspaceId, exportId, filename, session?.accessToken);
    } catch (err) {
      setErrorBanner(
        err instanceof DeskApiError ? err.message : `Failed to download ${filename}.`
      );
    } finally {
      setDownloadingFile(null);
    }
  };

  const isRecomputing = callPage?.status === 'recomputing';

  return (
    <div className="desk-panel-stack">
      <div className="desk-panel-toolbar">
        <div className="desk-toolbar-left">
          <span className="tag-pill">
            {callPage?.synthetic === false ? 'Loan Book' : 'Synthetic Book'}
          </span>
          <span className="tag-pill mono" data-testid="call-policy-version">
            {callPage?.policy_version ? `Policy v${callPage.policy_version}` : 'Approved Policy'}
          </span>
          {callPage?.as_of && <span className="tag-pill mono">As-of {callPage.as_of}</span>}
          {callPage?.ltv_basis && (
            <span className="desk-meta-note">Basis: {callPage.ltv_basis}</span>
          )}
          {callPage?.data_mode && (
            <span className="desk-meta-note mono">{callPage.data_mode}</span>
          )}
        </div>
        <div className="desk-toolbar-right">
          {isStaleOffline && (
            <span className="sev-badge sev-HIGH" data-testid="calls-stale-badge">
              STALE · OFFLINE
            </span>
          )}
          <button
            type="button"
            className="btn btn-xs active"
            disabled={
              exporting ||
              loading ||
              isRecomputing ||
              isStaleOffline ||
              !callPage?.snapshot_id
            }
            onClick={() => void handleExportCallList()}
            title="Operational call-list export (no checker approval required; always identifies last approved policy)"
          >
            <Download size={11} /> {exporting ? 'Exporting…' : 'Export Call List'}
          </button>
          <button
            type="button"
            className="btn btn-xs"
            disabled={loading || exporting}
            onClick={() => void loadCalls()}
          >
            <RefreshCw size={11} /> Refresh
          </button>
        </div>
      </div>

      {errorBanner && (
        <div className="desk-alert-banner desk-alert-error" role="alert">
          <ShieldAlert size={13} />
          <span>{errorBanner}</span>
        </div>
      )}

      {latestCallExport && (
        <div className="desk-export-receipt" data-testid="call-export-receipt">
          <div className="desk-export-receipt-head">
            <span className="mono" style={{ fontWeight: 700 }}>
              Operational Call Export · Policy v{latestCallExport.policy_version ?? '?'} ·{' '}
              {latestCallExport.schema_version}
            </span>
            <div className="desk-row-actions">
              {latestCallExport.files.map((fname) => (
                <button
                  key={fname}
                  type="button"
                  className="btn btn-xs"
                  disabled={downloadingFile === fname}
                  onClick={() => void handleDownloadFile(latestCallExport.export_id, fname)}
                >
                  <Download size={10} /> {fname}
                </button>
              ))}
            </div>
          </div>
          {Array.isArray(latestCallExport.manifest?.files) && (
            <div className="desk-manifest-hashes mono">
              {latestCallExport.manifest.files.map((f) => (
                <span key={f.filename}>
                  {f.filename}: <code>{f.sha256.slice(0, 16)}…</code> ({f.byte_count} B)
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      {isRecomputing ? (
        <div className="desk-recomputing-box" data-testid="call-recomputing-banner" role="status">
          <Loader2 size={16} className="desk-spin" />
          <div>
            <div style={{ fontWeight: 700 }}>
              Recomputing call list for approved Policy v{callPage?.policy_version ?? '?'}…
            </div>
            <div className="mono" style={{ fontSize: 10.5, color: 'var(--text-muted)' }}>
              HTTP 202 · Job status: {callPage?.job_status ?? 'queued'}
              {callPage?.job_id ? ` · ${callPage.job_id.slice(0, 8)}` : ''}. Previous policy rows
              are withheld until the matching snapshot completes.
            </div>
          </div>
        </div>
      ) : (
        <>
          <div className="desk-table-scroll">
            <table className="k-table k-table-dense" data-testid="calls-table">
              <thead>
                <tr>
                  <th>Account</th>
                  <th className="right">Debt (VND)</th>
                  <th className="right">Approved Coll. Now → Stress</th>
                  <th className="right">Desk LTV Now → Stress</th>
                  <th className="right">Market LTV</th>
                  <th>Status Now → Stress</th>
                  <th className="right">Shortfall ↓</th>
                </tr>
              </thead>
              <tbody>
                {loading && pricedRows.length === 0 ? (
                  <tr>
                    <td colSpan={7} className="empty-cell">
                      Loading approved-policy call list…
                    </td>
                  </tr>
                ) : pricedRows.length === 0 ? (
                  <tr>
                    <td colSpan={7} className="empty-cell">
                      No early-warning accounts for this approved policy snapshot.
                    </td>
                  </tr>
                ) : (
                  pricedRows.map((row) => (
                    <tr key={row.account_id}>
                      <td className="mono" style={{ fontWeight: 600 }}>
                        {row.account_id}
                        {row.newly_crossing && (
                          <span className="tag-pill" style={{ marginLeft: 5 }}>
                            NEW
                          </span>
                        )}
                      </td>
                      <td className="right mono">{formatVnd(row.loan_vnd)}</td>
                      <td className="right mono">
                        {formatVnd(row.approved_collateral_now_vnd)} →{' '}
                        {formatVnd(row.approved_collateral_stress_vnd)}
                      </td>
                      <td className="right mono">
                        {row.zero_capacity ? (
                          <span className="sev-badge sev-CRITICAL">ZERO CAPACITY</span>
                        ) : (
                          <>
                            <span>{formatLtvExact(row.ltv_now)}</span>
                            <span style={{ color: 'var(--text-muted)', margin: '0 4px' }}>→</span>
                            <strong
                              className={
                                row.status_stress === 'FORCE_SELL' ||
                                row.status_stress === 'MARGIN_CALL'
                                  ? 'num-neg'
                                  : ''
                              }
                            >
                              {formatLtvExact(row.ltv_stress)}
                            </strong>
                          </>
                        )}
                      </td>
                      <td className="right mono" style={{ color: 'var(--text-muted)' }}>
                        {formatLtvExact(row.market_ltv_now)} →{' '}
                        {formatLtvExact(row.market_ltv_stress)}
                      </td>
                      <td>
                        <span className={`desk-call-pill call-${row.status_now}`}>
                          {row.status_now}
                        </span>
                        <span style={{ color: 'var(--text-muted)', margin: '0 4px' }}>→</span>
                        <span className={`desk-call-pill call-${row.status_stress}`}>
                          {row.status_stress}
                        </span>
                      </td>
                      <td className="right mono">
                        <strong className={row.shortfall_vnd > 0 ? 'num-neg' : 'num-flat'}>
                          {formatVnd(row.shortfall_vnd)}
                        </strong>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>

          {missingRows.length > 0 && (
            <div className="desk-subpanel" data-testid="calls-data-missing-group">
              <div className="desk-subpanel-header">
                <span className="panel-title">
                  <AlertTriangle size={11} style={{ marginRight: 4, verticalAlign: -1 }} />
                  DATA_MISSING · Unpriced Holdings ({missingRows.length})
                </span>
                <span className="panel-meta">
                  Excluded from safe/OK counts; prices are never fabricated
                </span>
              </div>
              <table className="k-table k-table-dense">
                <thead>
                  <tr>
                    <th>Account</th>
                    <th className="right">Debt (VND)</th>
                    <th>Status</th>
                    <th>Missing Tickers</th>
                  </tr>
                </thead>
                <tbody>
                  {missingRows.map((row) => (
                    <tr key={row.account_id}>
                      <td className="mono" style={{ fontWeight: 600 }}>
                        {row.account_id}
                      </td>
                      <td className="right mono">{formatVnd(row.loan_vnd)}</td>
                      <td>
                        <span className="sev-badge sev-MEDIUM">DATA_MISSING</span>
                      </td>
                      <td className="mono">{row.missing_tickers.join(', ') || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {callPage?.next_cursor && (
            <div className="desk-pagination-bar">
              <button
                type="button"
                className="btn btn-xs"
                disabled={loading}
                onClick={() => void loadCalls({ append: true, cursor: callPage.next_cursor })}
              >
                Load More Accounts
              </button>
            </div>
          )}
        </>
      )}
    </div>
  );
};

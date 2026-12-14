import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Download,
  FileCheck2,
  GitCompare,
  History,
  Lock,
  RefreshCw,
  ShieldAlert,
} from 'lucide-react';
import {
  type AuditEventRow,
  type DeskSession,
  type ExportReceipt,
  type PolicySnapshotResponse,
  type PolicyVersionRow,
  formatRatioPct,
  parseDecimalRatio,
} from '../../types/desk';
import {
  DeskApiError,
  downloadExportFile,
  fetchAuditEvents,
  fetchPolicies,
  fetchPolicySnapshot,
} from '../../utils/deskApi';

export interface AuditPanelProps {
  workspaceId: string;
  session: DeskSession | null;
  refreshToken?: number;
  sessionExports?: ExportReceipt[];
  onPoliciesLoaded?: (policies: PolicyVersionRow[]) => void;
}

type AuditSubTab = 'audit' | 'policies' | 'exports';

interface PolicyDiffRow {
  ticker: string;
  exchange: string;
  oldRatio: number | null;
  newRatio: number | null;
}

function summarizeState(state: Record<string, unknown> | null): string {
  if (!state) return '—';
  const entries = Object.entries(state).slice(0, 3);
  if (entries.length === 0) return '—';
  return entries.map(([k, v]) => `${k}=${String(v)}`).join(', ');
}

export const AuditPanel: React.FC<AuditPanelProps> = ({
  workspaceId,
  session,
  refreshToken = 0,
  sessionExports = [],
  onPoliciesLoaded,
}) => {
  const onPoliciesLoadedRef = useRef(onPoliciesLoaded);
  onPoliciesLoadedRef.current = onPoliciesLoaded;
  const prevWorkspaceRef = useRef<string>(workspaceId);
  const [subTab, setSubTab] = useState<AuditSubTab>('audit');
  const [events, setEvents] = useState<AuditEventRow[]>([]);
  const [nextAuditCursor, setNextAuditCursor] = useState<string | null>(null);
  const [policies, setPolicies] = useState<PolicyVersionRow[]>([]);
  const [nextPolicyCursor, setNextPolicyCursor] = useState<string | null>(null);

  const [diffLoading, setDiffLoading] = useState<boolean>(false);
  const [diffTitle, setDiffTitle] = useState<string | null>(null);
  const [diffRows, setDiffRows] = useState<PolicyDiffRow[]>([]);
  const [snapshotCache, setSnapshotCache] = useState<Record<string, PolicySnapshotResponse>>({});

  const [loading, setLoading] = useState<boolean>(true);
  const [isStaleOffline, setIsStaleOffline] = useState<boolean>(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);

  const loadAuditAndPolicies = useCallback(async () => {
    if (!workspaceId) return;
    setLoading(true);
    try {
      const [auditPage, polPage] = await Promise.all([
        fetchAuditEvents(workspaceId, { limit: 100 }, session?.accessToken),
        fetchPolicies(workspaceId, { limit: 100 }, session?.accessToken),
      ]);
      setEvents(auditPage.items);
      setNextAuditCursor(auditPage.next_cursor);
      setPolicies(polPage.items);
      setNextPolicyCursor(polPage.next_cursor);
      onPoliciesLoadedRef.current?.(polPage.items);
      setIsStaleOffline(false);
      setErrorBanner(null);
    } catch (err) {
      const msg =
        err instanceof DeskApiError
          ? `Unable to load audit/policies (${err.status}): ${err.message}`
          : 'Desk API offline — showing last known audit snapshot.';
      setErrorBanner(msg);
      setIsStaleOffline(true);
    } finally {
      setLoading(false);
    }
  }, [workspaceId, session?.accessToken]);

  useEffect(() => {
    if (prevWorkspaceRef.current !== workspaceId) {
      prevWorkspaceRef.current = workspaceId;
      setEvents([]);
      setNextAuditCursor(null);
      setPolicies([]);
      setNextPolicyCursor(null);
      setDiffTitle(null);
      setDiffRows([]);
      setSnapshotCache({});
      setErrorBanner(null);
      setIsStaleOffline(false);
    }
  }, [workspaceId]);

  useEffect(() => {
    void loadAuditAndPolicies();
  }, [loadAuditAndPolicies, refreshToken]);

  const handleLoadMoreAudit = async () => {
    if (!nextAuditCursor) return;
    setLoading(true);
    try {
      const page = await fetchAuditEvents(
        workspaceId,
        { cursor: nextAuditCursor, limit: 100 },
        session?.accessToken
      );
      setEvents((prev) =>
        Array.from(new Map([...prev, ...page.items].map((ev) => [ev.event_id, ev])).values())
      );
      setNextAuditCursor(page.next_cursor);
      setIsStaleOffline(false);
    } catch (err) {
      setErrorBanner(err instanceof DeskApiError ? err.message : 'Failed to load next audit page.');
      setIsStaleOffline(true);
    } finally {
      setLoading(false);
    }
  };

  const handleLoadMorePolicies = async () => {
    if (!nextPolicyCursor) return;
    setLoading(true);
    try {
      const page = await fetchPolicies(
        workspaceId,
        { cursor: nextPolicyCursor, limit: 100 },
        session?.accessToken
      );
      setPolicies((prev) => {
        const merged = Array.from(
          new Map([...prev, ...page.items].map((p) => [p.id, p])).values()
        );
        onPoliciesLoadedRef.current?.(merged);
        return merged;
      });
      setNextPolicyCursor(page.next_cursor);
      setIsStaleOffline(false);
    } catch (err) {
      setErrorBanner(err instanceof DeskApiError ? err.message : 'Failed to load policy history.');
      setIsStaleOffline(true);
    } finally {
      setLoading(false);
    }
  };

  const ensurePolicySnapshot = async (policyId: string): Promise<PolicySnapshotResponse> => {
    if (snapshotCache[policyId]) return snapshotCache[policyId];
    const snap = await fetchPolicySnapshot(workspaceId, policyId, session?.accessToken);
    setSnapshotCache((prev) => ({ ...prev, [policyId]: snap }));
    return snap;
  };

  const handleDiffPolicy = async (policy: PolicyVersionRow) => {
    setDiffLoading(true);
    setErrorBanner(null);
    try {
      const currentSnap = await ensurePolicySnapshot(policy.id);
      if (!policy.parent_id) {
        setDiffTitle(`Policy v${policy.version} (${policy.source_kind}) — ${currentSnap.items.length} tickers`);
        setDiffRows(
          currentSnap.items.map((item) => ({
            ticker: item.ticker,
            exchange: item.exchange,
            oldRatio: null,
            newRatio: parseDecimalRatio(item.ratio_pct),
          }))
        );
        return;
      }

      const parentSnap = await ensurePolicySnapshot(policy.parent_id);
      const oldMap = new Map(
        parentSnap.items.map((it) => [it.ticker, { exchange: it.exchange, ratio: parseDecimalRatio(it.ratio_pct) }])
      );
      const newMap = new Map(
        currentSnap.items.map((it) => [it.ticker, { exchange: it.exchange, ratio: parseDecimalRatio(it.ratio_pct) }])
      );
      const allTickers = Array.from(new Set([...oldMap.keys(), ...newMap.keys()])).sort();
      const changes: PolicyDiffRow[] = [];
      for (const tk of allTickers) {
        const oldEntry = oldMap.get(tk);
        const newEntry = newMap.get(tk);
        const oldR = oldEntry ? oldEntry.ratio : null;
        const newR = newEntry ? newEntry.ratio : null;
        if (oldR !== newR) {
          changes.push({
            ticker: tk,
            exchange: newEntry?.exchange ?? oldEntry?.exchange ?? '—',
            oldRatio: oldR,
            newRatio: newR,
          });
        }
      }
      setDiffTitle(`Diff: Policy v${policy.version} vs v${parentSnap.version.version} (${changes.length} changes)`);
      setDiffRows(changes);
    } catch (err) {
      setErrorBanner(
        err instanceof DeskApiError ? err.message : 'Unable to load policy snapshot diff.'
      );
    } finally {
      setDiffLoading(false);
    }
  };

  const handleDownload = async (exportId: string, filename: string) => {
    const key = `${exportId}:${filename}`;
    setDownloadingKey(key);
    setErrorBanner(null);
    try {
      await downloadExportFile(workspaceId, exportId, filename, session?.accessToken);
    } catch (err) {
      setErrorBanner(
        err instanceof DeskApiError ? err.message : `Failed to download ${filename}.`
      );
    } finally {
      setDownloadingKey(null);
    }
  };

  const policiesById = useMemo(
    () => new Map(policies.map((p) => [p.id, p])),
    [policies]
  );

  return (
    <div className="desk-panel-stack">
      <div className="desk-panel-toolbar">
        <div className="desk-toolbar-left">
          <div className="segmented">
            <button
              type="button"
              className={subTab === 'audit' ? 'active' : ''}
              onClick={() => setSubTab('audit')}
            >
              Audit Log ({events.length})
            </button>
            <button
              type="button"
              className={subTab === 'policies' ? 'active' : ''}
              onClick={() => setSubTab('policies')}
            >
              Policy History ({policies.length})
            </button>
            <button
              type="button"
              className={subTab === 'exports' ? 'active' : ''}
              onClick={() => setSubTab('exports')}
            >
              Exports ({sessionExports.length})
            </button>
          </div>
          <span className="tag-pill" title="Append-only in PostgreSQL; no UPDATE or DELETE allowed">
            <Lock size={10} /> Immutable Audit
          </span>
        </div>
        <div className="desk-toolbar-right">
          {isStaleOffline && (
            <span className="sev-badge sev-HIGH" data-testid="audit-stale-badge">
              STALE · OFFLINE
            </span>
          )}
          <button
            type="button"
            className="btn btn-xs"
            disabled={loading}
            onClick={() => void loadAuditAndPolicies()}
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

      {subTab === 'audit' && (
        <>
          <div className="desk-table-scroll">
            <table className="k-table k-table-dense" data-testid="audit-log-table">
              <thead>
                <tr>
                  <th>UTC Timestamp</th>
                  <th>Action</th>
                  <th>Entity</th>
                  <th>Actor Role</th>
                  <th>Reason</th>
                  <th>After State</th>
                </tr>
              </thead>
              <tbody>
                {loading && events.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="empty-cell">
                      Loading immutable audit trail…
                    </td>
                  </tr>
                ) : events.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="empty-cell">
                      No audit events recorded yet.
                    </td>
                  </tr>
                ) : (
                  events.map((ev) => (
                    <tr key={ev.event_id}>
                      <td className="mono">{ev.created_at.replace('T', ' ').replace('Z', '')}</td>
                      <td className="mono" style={{ fontWeight: 600 }}>
                        {ev.action}
                      </td>
                      <td className="mono">
                        {ev.entity_type}:{ev.entity_id.slice(0, 8)}
                      </td>
                      <td>
                        <span className={`desk-role-pill role-${ev.actor_role}`}>
                          {ev.actor_role}
                        </span>
                      </td>
                      <td className="cell-wrap">
                        {ev.reason ? ev.reason : <span className="num-flat">—</span>}
                      </td>
                      <td className="mono cell-wrap" style={{ fontSize: 10.5, color: 'var(--text-muted)' }}>
                        {summarizeState(ev.after_state)}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          {nextAuditCursor && (
            <div className="desk-pagination-bar">
              <button
                type="button"
                className="btn btn-xs"
                disabled={loading}
                onClick={() => void handleLoadMoreAudit()}
              >
                Load More
              </button>
            </div>
          )}
        </>
      )}

      {subTab === 'policies' && (
        <div className="desk-table-scroll">
          <table className="k-table k-table-dense" data-testid="policy-history-table">
            <thead>
              <tr>
                <th>Version</th>
                <th>Source Kind</th>
                <th>As-Of</th>
                <th>Approved At (UTC)</th>
                <th>Batch</th>
                <th className="right">Inspect / Diff</th>
              </tr>
            </thead>
            <tbody>
              {policies.length === 0 ? (
                <tr>
                  <td colSpan={6} className="empty-cell">
                    No policy versions available.
                  </td>
                </tr>
              ) : (
                policies.map((pol) => {
                  const parentPol = pol.parent_id ? policiesById.get(pol.parent_id) : null;
                  return (
                    <tr key={pol.id}>
                      <td className="mono" style={{ fontWeight: 700 }}>
                        v{pol.version}
                      </td>
                      <td>
                        <span className="tag-pill mono">{pol.source_kind}</span>
                      </td>
                      <td className="mono">{pol.as_of}</td>
                      <td className="mono">
                        {pol.approved_at.replace('T', ' ').replace('Z', '')}
                      </td>
                      <td className="mono">
                        {pol.batch_id ? pol.batch_id.slice(0, 8) : 'baseline'}
                      </td>
                      <td className="right">
                        <button
                          type="button"
                          className="btn btn-xs"
                          disabled={diffLoading}
                          onClick={() => void handleDiffPolicy(pol)}
                        >
                          {parentPol ? (
                            <>
                              <GitCompare size={10} /> Diff vs v{parentPol.version}
                            </>
                          ) : (
                            <>
                              <History size={10} /> View Snapshot
                            </>
                          )}
                        </button>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>

          {nextPolicyCursor && (
            <div className="desk-pagination-bar">
              <button
                type="button"
                className="btn btn-xs"
                disabled={loading}
                onClick={() => void handleLoadMorePolicies()}
              >
                Load More Versions
              </button>
            </div>
          )}

          {diffTitle && (
            <div className="desk-subpanel" data-testid="policy-diff-table">
              <div className="desk-subpanel-header">
                <span className="panel-title">{diffTitle}</span>
              </div>
              {diffRows.length === 0 ? (
                <div className="desk-empty-inline">No ticker ratio differences found.</div>
              ) : (
                <table className="k-table k-table-dense">
                  <thead>
                    <tr>
                      <th>Ticker</th>
                      <th>Exchange</th>
                      <th className="right">Previous Ratio</th>
                      <th className="right">New Ratio</th>
                    </tr>
                  </thead>
                  <tbody>
                    {diffRows.map((d) => (
                      <tr key={d.ticker}>
                        <td className="mono" style={{ fontWeight: 700 }}>
                          {d.ticker}
                        </td>
                        <td className="mono">{d.exchange}</td>
                        <td className="right mono">
                          {d.oldRatio === null ? '—' : formatRatioPct(d.oldRatio)}
                        </td>
                        <td className="right mono">
                          <strong
                            className={
                              d.oldRatio !== null && d.newRatio !== null && d.newRatio < d.oldRatio
                                ? 'num-neg'
                                : d.oldRatio !== null && d.newRatio !== null && d.newRatio > d.oldRatio
                                  ? 'num-pos'
                                  : ''
                            }
                          >
                            {d.newRatio === null ? '—' : formatRatioPct(d.newRatio)}
                          </strong>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          )}
        </div>
      )}

      {subTab === 'exports' && (
        <div className="desk-table-scroll" data-testid="audit-exports-view">
          {sessionExports.length === 0 ? (
            <div className="desk-empty-inline">
              No exports registered in this session yet. Export the operational Call List from CALL
              or export a checker-approved Policy Batch from DESK.
            </div>
          ) : (
            sessionExports.map((exp) => (
              <div key={exp.export_id} className="desk-export-card">
                <div className="desk-export-receipt-head">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    <FileCheck2 size={13} />
                    <span className="mono" style={{ fontWeight: 700 }}>
                      {exp.package_kind === 'approved_batch'
                        ? 'Approved Policy + Call Package'
                        : 'Operational Call List Package'}
                    </span>
                    <span className="tag-pill mono">Policy v{exp.policy_version ?? '?'}</span>
                    <span className="tag-pill mono">{exp.schema_version}</span>
                    {exp.historical_policy && (
                      <span className="sev-badge sev-MEDIUM">HISTORICAL POLICY</span>
                    )}
                  </div>
                  <div className="desk-row-actions">
                    {exp.files.map((fname) => {
                      const dlKey = `${exp.export_id}:${fname}`;
                      return (
                        <button
                          key={fname}
                          type="button"
                          className="btn btn-xs"
                          disabled={downloadingKey === dlKey}
                          onClick={() => void handleDownload(exp.export_id, fname)}
                        >
                          <Download size={10} /> {fname}
                        </button>
                      );
                    })}
                  </div>
                </div>
                {Array.isArray(exp.manifest?.files) && exp.manifest.files.length > 0 && (
                  <table className="k-table k-table-dense" style={{ marginTop: 6 }}>
                    <thead>
                      <tr>
                        <th>Filename</th>
                        <th className="right">Bytes</th>
                        <th>SHA-256 Digest</th>
                      </tr>
                    </thead>
                    <tbody>
                      {exp.manifest.files.map((mf) => (
                        <tr key={mf.filename}>
                          <td className="mono" style={{ fontWeight: 600 }}>
                            {mf.filename}
                          </td>
                          <td className="right mono">{mf.byte_count.toLocaleString('en-US')}</td>
                          <td className="mono" style={{ fontSize: 10.5 }}>
                            {mf.sha256}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
};

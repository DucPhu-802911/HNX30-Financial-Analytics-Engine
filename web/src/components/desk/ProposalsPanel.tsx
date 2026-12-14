import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  Download,
  ExternalLink,
  Layers,
  Lock,
  RefreshCw,
  Send,
  ShieldAlert,
  SlidersHorizontal,
  X,
} from 'lucide-react';
import {
  type BatchRow,
  type DecisionRow,
  type DeskSession,
  type ExportReceipt,
  type ProposalRow,
  formatRatioPct,
  isRegulatoryProposal,
  parseDecimalRatio,
  parseProbability,
} from '../../types/desk';
import {
  DeskApiError,
  createBatch,
  decideProposal,
  fetchBatches,
  fetchProposals,
  generateIdempotencyKey,
  registerBatchExport,
  reviewBatch,
  submitBatch,
} from '../../utils/deskApi';
import {
  canExportApprovedBatch,
  findCurrentProposal,
  formatProposalReasons,
} from '../../utils/deskState';

export interface ProposalsPanelProps {
  workspaceId: string;
  session: DeskSession | null;
  refreshToken?: number;
  latestCallSnapshotId?: string | null;
  latestCallPolicyId?: string | null;
  latestCallStatus?: 'ready' | 'recomputing';
  currentPolicyVersion?: number | null;
  policyIdByBatchId?: Record<string, string>;
  onSelectTicker?: (ticker: string) => void;
  onDataChanged?: () => void;
  onBatchApproved?: (info: {
    batchId: string;
    policyId: string | null;
    policyVersion: number | null;
  }) => void;
  onWorkspaceRetired?: (activeWorkspaceId: string | null) => void;
  onExportRegistered?: (receipt: ExportReceipt) => void;
}

const ALLOWED_RATIOS = ['0', '20', '30', '40', '50'];

export const ProposalsPanel: React.FC<ProposalsPanelProps> = ({
  workspaceId,
  session,
  refreshToken = 0,
  latestCallSnapshotId = null,
  latestCallPolicyId = null,
  latestCallStatus = 'ready',
  currentPolicyVersion = null,
  policyIdByBatchId = {},
  onSelectTicker,
  onDataChanged,
  onBatchApproved,
  onWorkspaceRetired,
  onExportRegistered,
}) => {
  const [proposals, setProposals] = useState<ProposalRow[]>([]);
  const [nextProposalCursor, setNextProposalCursor] = useState<string | null>(null);
  const [batches, setBatches] = useState<BatchRow[]>([]);
  const [decisionsByProposal, setDecisionsByProposal] = useState<Record<string, DecisionRow>>({});
  const [selectedProposalIds, setSelectedProposalIds] = useState<Set<string>>(new Set());

  const [loading, setLoading] = useState<boolean>(true);
  const [inFlight, setInFlight] = useState<boolean>(false);
  const [isStaleOffline, setIsStaleOffline] = useState<boolean>(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [conflictBanner, setConflictBanner] = useState<string | null>(null);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);

  const [tickerFilter, setTickerFilter] = useState<string>('');
  const [showSuperseded, setShowSuperseded] = useState<boolean>(false);

  // Inline override editor state (preserved across 409 conflicts and rebound to the refreshed active proposal)
  const [overrideDraftProposal, setOverrideDraftProposal] = useState<ProposalRow | null>(null);
  const [overrideRatio, setOverrideRatio] = useState<string>('30');
  const [overrideReason, setOverrideReason] = useState<string>('');
  const [overrideValidationErr, setOverrideValidationErr] = useState<string | null>(null);

  // Checker review reason state
  const [reviewReasons, setReviewReasons] = useState<Record<string, string>>({});

  // Retain Idempotency-Key across retries of the exact same mutation payload
  const idemKeysRef = useRef<Map<string, string>>(new Map());
  const prevWorkspaceRef = useRef<string>(workspaceId);

  const getOrCreateIdemKey = (fingerprint: string): string => {
    const existing = idemKeysRef.current.get(fingerprint);
    if (existing) return existing;
    const created = generateIdempotencyKey();
    idemKeysRef.current.set(fingerprint, created);
    return created;
  };

  const clearIdemKey = (fingerprint: string) => {
    idemKeysRef.current.delete(fingerprint);
  };

  // Clear stale selections & draft state when workspace rotates to a new generation
  useEffect(() => {
    if (prevWorkspaceRef.current !== workspaceId) {
      prevWorkspaceRef.current = workspaceId;
      setProposals([]);
      setNextProposalCursor(null);
      setBatches([]);
      setSelectedProposalIds(new Set());
      setDecisionsByProposal({});
      setOverrideDraftProposal(null);
      setOverrideReason('');
      setOverrideValidationErr(null);
      setConflictBanner(null);
      setErrorBanner(null);
      setStatusNotice(null);
      setIsStaleOffline(false);
      idemKeysRef.current.clear();
    }
  }, [workspaceId]);

  const loadData = useCallback(
    async (opts?: { appendProposals?: boolean; cursor?: string | null }) => {
      if (!workspaceId) return;
      if (!opts?.appendProposals) {
        setLoading(true);
      }
      try {
        const [propPage, batchPage] = await Promise.all([
          fetchProposals(
            workspaceId,
            { cursor: opts?.cursor ?? null, limit: 100 },
            session?.accessToken
          ),
          opts?.appendProposals
            ? Promise.resolve(null)
            : fetchBatches(workspaceId, { limit: 100 }, session?.accessToken),
        ]);

        setProposals((prev) =>
          opts?.appendProposals ? [...prev, ...propPage.items] : propPage.items
        );
        setNextProposalCursor(propPage.next_cursor);
        if (batchPage) {
          setBatches(batchPage.items);
        }
        setIsStaleOffline(false);
        setErrorBanner(null);
      } catch (err) {
        const msg =
          err instanceof DeskApiError
            ? `Failed to load proposals (${err.status}): ${err.message}`
            : 'Desk API offline — showing last known snapshot.';
        setErrorBanner(msg);
        setIsStaleOffline(true);
      } finally {
        setLoading(false);
      }
    },
    [workspaceId, session?.accessToken]
  );

  useEffect(() => {
    void loadData();
  }, [loadData, refreshToken]);

  const handleMutationError = (err: unknown, contextLabel: string) => {
    if (err instanceof DeskApiError) {
      if (err.status === 409 && err.code === 'workspace_retired') {
        setSelectedProposalIds(new Set());
        setDecisionsByProposal({});
        setOverrideDraftProposal(null);
        setOverrideReason('');
        onWorkspaceRetired?.(err.activeWorkspaceId);
        return;
      }
      if (err.status === 409) {
        setConflictBanner(
          `Conflict (409) during ${contextLabel}: ${err.message} Please review the new evidence before re-submitting; your entered reason has been preserved.`
        );
        void loadData();
        return;
      }
      if (err.status === 401) {
        setErrorBanner(`Session expired (401): ${err.message}. Please refresh session or sign in again.`);
        return;
      }
      if (err.status === 403) {
        setErrorBanner(`Permission denied (403): ${err.message}`);
        return;
      }
      if (err.status === 422) {
        setErrorBanner(`Validation rejected (422): ${err.message}`);
        return;
      }
      if (err.status === 429) {
        setErrorBanner(
          `Rate limited (429): ${err.message}${err.retryAfterSeconds ? ` (retry after ${err.retryAfterSeconds}s)` : ''}`
        );
        return;
      }
      setErrorBanner(`Service error (${err.status}): ${err.message}`);
      if (err.isNetworkError || err.status >= 500) {
        setIsStaleOffline(true);
      }
      return;
    }
    setErrorBanner(`Unexpected error during ${contextLabel}.`);
  };

  const role = session?.role ?? 'visitor';
  const accessToken = session?.accessToken ?? null;
  const canMakerAct = role === 'maker' && Boolean(accessToken) && !isStaleOffline;
  const canCheckerAct = role === 'checker' && Boolean(accessToken) && !isStaleOffline;

  const visibleProposals = useMemo(() => {
    const q = tickerFilter.trim().toUpperCase();
    return proposals.filter((p) => {
      if (!showSuperseded && p.status === 'superseded') return false;
      if (q && !p.ticker.toUpperCase().includes(q) && !p.exchange.toUpperCase().includes(q)) {
        return false;
      }
      return true;
    });
  }, [proposals, tickerFilter, showSuperseded]);

  const openOverrideEditor = (proposal: ProposalRow) => {
    setOverrideDraftProposal(proposal);
    const defaultRatio = String(Math.round(parseDecimalRatio(proposal.proposed_ratio_pct)));
    setOverrideRatio(ALLOWED_RATIOS.includes(defaultRatio) ? defaultRatio : '30');
    setOverrideValidationErr(null);
    setConflictBanner(null);
    setErrorBanner(null);
  };

  const handleApproveProposal = async (proposal: ProposalRow) => {
    if (!canMakerAct || !accessToken) return;
    const fp = `decide:${workspaceId}:${proposal.id}:r${proposal.revision}:approve`;
    const idemKey = getOrCreateIdemKey(fp);
    setInFlight(true);
    setErrorBanner(null);
    setConflictBanner(null);
    setStatusNotice(null);
    try {
      const decision = await decideProposal(
        workspaceId,
        proposal.id,
        {
          action: 'approve',
          ratio_pct: null,
          reason: null,
          expected_revision: proposal.revision,
        },
        accessToken,
        idemKey
      );
      clearIdemKey(fp);
      setDecisionsByProposal((prev) => ({ ...prev, [proposal.id]: decision }));
      setSelectedProposalIds((prev) => new Set(prev).add(proposal.id));
      setStatusNotice(`Approved ${proposal.ticker} at ${formatRatioPct(decision.ratio_pct)}.`);
      await loadData();
      onDataChanged?.();
    } catch (err) {
      handleMutationError(err, `approving ${proposal.ticker}`);
    } finally {
      setInFlight(false);
    }
  };

  const handleSubmitOverride = async (proposal: ProposalRow) => {
    if (!canMakerAct || !accessToken) return;
    const trimmedReason = overrideReason.trim();
    if (!trimmedReason) {
      setOverrideValidationErr('Override reason is required (non-whitespace text).');
      return;
    }
    const numericRatio = Number(overrideRatio);
    if (!Number.isFinite(numericRatio) || numericRatio < 0 || numericRatio > 50) {
      setOverrideValidationErr('Override ratio must be between 0% and 50%.');
      return;
    }

    setOverrideValidationErr(null);
    setErrorBanner(null);
    setConflictBanner(null);
    setStatusNotice(null);

    const fp = `decide:${workspaceId}:${proposal.id}:r${proposal.revision}:override:${numericRatio}:${trimmedReason}`;
    const idemKey = getOrCreateIdemKey(fp);
    setInFlight(true);
    try {
      const decision = await decideProposal(
        workspaceId,
        proposal.id,
        {
          action: 'override',
          ratio_pct: numericRatio,
          reason: trimmedReason,
          expected_revision: proposal.revision,
        },
        accessToken,
        idemKey
      );
      clearIdemKey(fp);
      setDecisionsByProposal((prev) => ({ ...prev, [proposal.id]: decision }));
      setSelectedProposalIds((prev) => new Set(prev).add(proposal.id));
      setOverrideDraftProposal(null);
      setOverrideReason('');
      setStatusNotice(
        `Overrode ${proposal.ticker} to ${formatRatioPct(decision.ratio_pct)} ("${trimmedReason}").`
      );
      await loadData();
      onDataChanged?.();
    } catch (err) {
      handleMutationError(err, `overriding ${proposal.ticker}`);
    } finally {
      setInFlight(false);
    }
  };

  const toggleSelectProposal = (proposalId: string) => {
    setSelectedProposalIds((prev) => {
      const next = new Set(prev);
      if (next.has(proposalId)) next.delete(proposalId);
      else next.add(proposalId);
      return next;
    });
  };

  const selectedDecidedProposals = useMemo(() => {
    return proposals.filter((p) => {
      const dec = decisionsByProposal[p.id];
      return (
        p.status === 'decided' &&
        selectedProposalIds.has(p.id) &&
        Boolean(dec) &&
        dec.proposal_revision === p.revision
      );
    });
  }, [proposals, selectedProposalIds, decisionsByProposal]);

  const handleCreateBatch = async () => {
    if (!canMakerAct || !accessToken || selectedDecidedProposals.length === 0) return;
    const first = selectedDecidedProposals[0];
    const decisionIds = selectedDecidedProposals.map((p) => decisionsByProposal[p.id].id);
    const fp = `create-batch:${workspaceId}:${first.base_policy_id}:${first.run_id}:${decisionIds.join(',')}`;
    const idemKey = getOrCreateIdemKey(fp);
    setInFlight(true);
    setErrorBanner(null);
    setConflictBanner(null);
    setStatusNotice(null);
    try {
      const batch = await createBatch(
        workspaceId,
        {
          decision_ids: decisionIds,
          base_policy_id: first.base_policy_id,
          run_id: first.run_id,
        },
        accessToken,
        idemKey
      );
      clearIdemKey(fp);
      setStatusNotice(`Created draft batch ${batch.id.slice(0, 8)} with ${decisionIds.length} decision(s).`);
      await loadData();
      onDataChanged?.();
    } catch (err) {
      handleMutationError(err, 'creating batch');
    } finally {
      setInFlight(false);
    }
  };

  const handleSubmitBatch = async (batch: BatchRow) => {
    if (!canMakerAct || !accessToken) return;
    const fp = `submit-batch:${workspaceId}:${batch.id}:r${batch.revision}`;
    const idemKey = getOrCreateIdemKey(fp);
    setInFlight(true);
    setErrorBanner(null);
    setConflictBanner(null);
    setStatusNotice(null);
    try {
      await submitBatch(workspaceId, batch.id, { expected_revision: batch.revision }, accessToken, idemKey);
      clearIdemKey(fp);
      setStatusNotice(`Submitted batch ${batch.id.slice(0, 8)} for Checker review.`);
      await loadData();
      onDataChanged?.();
    } catch (err) {
      handleMutationError(err, 'submitting batch');
    } finally {
      setInFlight(false);
    }
  };

  const handleReviewBatch = async (batch: BatchRow, action: 'approve' | 'reject') => {
    if (!canCheckerAct || !accessToken) return;
    if (session?.actor.user_id && batch.maker_id === session.actor.user_id) {
      setErrorBanner('Maker cannot check their own batch (403 policy).');
      return;
    }
    const reason = (reviewReasons[batch.id] ?? '').trim() || null;
    const fp = `review-batch:${workspaceId}:${batch.id}:r${batch.revision}:${action}:${reason ?? ''}`;
    const idemKey = getOrCreateIdemKey(fp);
    setInFlight(true);
    setErrorBanner(null);
    setConflictBanner(null);
    setStatusNotice(null);
    try {
      const reviewed = await reviewBatch(
        workspaceId,
        batch.id,
        { action, reason, expected_revision: batch.revision },
        accessToken,
        idemKey
      );
      clearIdemKey(fp);
      if (action === 'approve') {
        onBatchApproved?.({
          batchId: batch.id,
          policyId: reviewed.policy_version?.id ?? null,
          policyVersion: reviewed.policy_version?.version ?? null,
        });
      }
      setStatusNotice(
        action === 'approve'
          ? `Batch ${batch.id.slice(0, 8)} approved${reviewed.policy_version ? ` → Policy v${reviewed.policy_version.version}` : ''}. Call snapshot recomputing.`
          : `Batch ${batch.id.slice(0, 8)} rejected.`
      );
      await loadData();
      onDataChanged?.();
    } catch (err) {
      handleMutationError(err, `${action}ing batch`);
    } finally {
      setInFlight(false);
    }
  };

  const handleExportBatch = async (batch: BatchRow) => {
    if (!accessToken || (role !== 'maker' && role !== 'checker') || isStaleOffline) return;
    if (!latestCallSnapshotId) {
      setErrorBanner('Cannot export policy batch yet: waiting for matching call snapshot.');
      return;
    }
    const fp = `export-batch:${workspaceId}:${batch.id}:${latestCallSnapshotId}`;
    const idemKey = getOrCreateIdemKey(fp);
    setInFlight(true);
    setErrorBanner(null);
    setConflictBanner(null);
    setStatusNotice(null);
    try {
      const receipt = await registerBatchExport(
        workspaceId,
        batch.id,
        latestCallSnapshotId,
        accessToken,
        idemKey
      );
      clearIdemKey(fp);
      onExportRegistered?.(receipt);
      setStatusNotice(
        `Registered policy export ${receipt.export_id.slice(0, 8)} (${receipt.files.length} files, Policy v${receipt.policy_version ?? '?'}).`
      );
      await loadData();
      onDataChanged?.();
    } catch (err) {
      handleMutationError(err, 'exporting approved batch');
    } finally {
      setInFlight(false);
    }
  };

  const editingProposal = useMemo(
    () => findCurrentProposal(proposals, overrideDraftProposal),
    [proposals, overrideDraftProposal]
  );

  return (
    <div className="desk-panel-stack">
      <div className="desk-panel-toolbar">
        <div className="desk-toolbar-left">
          <span className="tag-pill mono">
            {currentPolicyVersion ? `Policy v${currentPolicyVersion}` : 'Policy Active'}
          </span>
          <input
            type="text"
            className="k-input"
            style={{ width: 140 }}
            placeholder="Filter ticker…"
            aria-label="Filter proposals by ticker"
            value={tickerFilter}
            onChange={(e) => setTickerFilter(e.target.value)}
          />
          <label className="desk-check-label">
            <input
              type="checkbox"
              checked={showSuperseded}
              onChange={(e) => setShowSuperseded(e.target.checked)}
            />
            <span>Show superseded</span>
          </label>
          {role === 'visitor' && (
            <span className="desk-readonly-note">
              Read-only visitor · sign in as Maker or Checker to act
            </span>
          )}
        </div>
        <div className="desk-toolbar-right">
          {isStaleOffline && (
            <span className="sev-badge sev-HIGH" data-testid="proposals-stale-badge">
              STALE · OFFLINE
            </span>
          )}
          {canMakerAct && selectedDecidedProposals.length > 0 && (
            <button
              type="button"
              className="btn btn-xs active"
              disabled={inFlight}
              onClick={() => void handleCreateBatch()}
            >
              <Layers size={11} /> Create Batch ({selectedDecidedProposals.length})
            </button>
          )}
          <button
            type="button"
            className="btn btn-xs"
            disabled={loading || inFlight}
            onClick={() => void loadData()}
          >
            <RefreshCw size={11} /> Refresh
          </button>
        </div>
      </div>

      {conflictBanner && (
        <div className="desk-alert-banner desk-alert-warn" role="alert">
          <AlertTriangle size={13} />
          <span>{conflictBanner}</span>
        </div>
      )}

      {errorBanner && (
        <div className="desk-alert-banner desk-alert-error" role="alert">
          <ShieldAlert size={13} />
          <span>{errorBanner}</span>
        </div>
      )}

      {statusNotice && (
        <div className="desk-alert-banner desk-alert-ok" role="status">
          <Check size={13} />
          <span>{statusNotice}</span>
        </div>
      )}

      {editingProposal && canMakerAct && (
        <div className="desk-override-box" data-testid="override-editor">
          <div className="desk-override-header">
            <span className="mono" style={{ fontWeight: 700 }}>
              Override {editingProposal.ticker} ({editingProposal.exchange}) · Rev{' '}
              {editingProposal.revision} · As-of {editingProposal.as_of}
            </span>
            <button
              type="button"
              className="btn-link"
              onClick={() => {
                setOverrideDraftProposal(null);
                setOverrideValidationErr(null);
              }}
              aria-label="Close override form"
            >
              <X size={12} /> Close
            </button>
          </div>
          {isRegulatoryProposal(editingProposal) && (
            <div className="desk-reg-warning">
              <Lock size={11} />
              <span>
                Official regulatory exclusion (0% hard rule): positive ratio overrides are rejected
                by the database.
              </span>
            </div>
          )}
          <div className="desk-override-controls">
            <label className="desk-field-inline">
              <span>Override Ratio</span>
              <select
                aria-label="Override Ratio"
                className="k-select"
                value={overrideRatio}
                onChange={(e) => setOverrideRatio(e.target.value)}
                disabled={inFlight}
              >
                {ALLOWED_RATIOS.map((r) => (
                  <option key={r} value={r}>
                    {r}%
                  </option>
                ))}
              </select>
            </label>
            <label className="desk-field-inline" style={{ flex: 1, minWidth: 200 }}>
              <span>Override Reason</span>
              <input
                type="text"
                aria-label="Override Reason"
                className="k-input"
                style={{ width: '100%' }}
                placeholder="Required non-whitespace rationale (e.g. liquidity cut)"
                value={overrideReason}
                onChange={(e) => {
                  setOverrideReason(e.target.value);
                  if (overrideValidationErr) setOverrideValidationErr(null);
                }}
                disabled={inFlight}
              />
            </label>
            <button
              type="button"
              className="btn btn-xs active"
              disabled={inFlight}
              onClick={() => void handleSubmitOverride(editingProposal)}
            >
              Submit Override
            </button>
          </div>
          {overrideValidationErr && (
            <div className="desk-inline-error" role="alert">
              {overrideValidationErr}
            </div>
          )}
        </div>
      )}

      <div className="desk-table-scroll">
        <table className="k-table k-table-dense" data-testid="proposals-table">
          <thead>
            <tr>
              {role === 'maker' && <th style={{ width: 24 }}></th>}
              <th>Ticker</th>
              <th>Action</th>
              <th className="right">Current → Proposed</th>
              <th className="right">p_ineligible</th>
              <th>Evidence Date</th>
              <th>Reasons &amp; Sources</th>
              <th>Status / Decision</th>
              {role === 'maker' && <th className="right">Maker Actions</th>}
            </tr>
          </thead>
          <tbody>
            {loading && proposals.length === 0 ? (
              <tr>
                <td colSpan={role === 'maker' ? 9 : 7} className="empty-cell">
                  Loading proposals…
                </td>
              </tr>
            ) : visibleProposals.length === 0 ? (
              <tr>
                <td colSpan={role === 'maker' ? 9 : 7} className="empty-cell">
                  No proposals in this workspace.
                </td>
              </tr>
            ) : (
              visibleProposals.map((p) => {
                const prob = parseProbability(p.p_ineligible_next);
                const regLocked = isRegulatoryProposal(p);
                const rawDecision = decisionsByProposal[p.id];
                const decision =
                  rawDecision && rawDecision.proposal_revision === p.revision
                    ? rawDecision
                    : undefined;
                const canDecideRow =
                  canMakerAct && (p.status === 'proposed' || p.status === 'decided');
                const isSelected = selectedProposalIds.has(p.id);
                const formattedReasons = formatProposalReasons(p.reasons);
                return (
                  <tr key={p.id}>
                    {role === 'maker' && (
                      <td className="center">
                        <input
                          type="checkbox"
                          aria-label={`Select ${p.ticker} for batch`}
                          checked={isSelected}
                          disabled={p.status !== 'decided' || !decision || inFlight}
                          onChange={() => toggleSelectProposal(p.id)}
                        />
                      </td>
                    )}
                    <td>
                      <button
                        type="button"
                        className="btn-link mono"
                        style={{ padding: 0, fontWeight: 700 }}
                        onClick={() => onSelectTicker?.(p.ticker)}
                      >
                        {p.ticker}
                      </button>{' '}
                      <span className="tag-pill mono">{p.exchange}</span>
                    </td>
                    <td>
                      <span className={`desk-status-pill status-${p.action}`}>
                        {p.action.replace('_', ' ')}
                      </span>
                      {regLocked && (
                        <span
                          className="sev-badge sev-CRITICAL"
                          style={{ marginLeft: 4 }}
                          title="Official regulatory exclusion: 0% hard rule"
                        >
                          REG 0%
                        </span>
                      )}
                    </td>
                    <td className="right mono">
                      <span>{formatRatioPct(p.current_ratio_pct)}</span>
                      <span style={{ color: 'var(--text-muted)', margin: '0 4px' }}>→</span>
                      <strong
                        className={
                          parseDecimalRatio(p.proposed_ratio_pct) <
                          parseDecimalRatio(p.current_ratio_pct)
                            ? 'num-neg'
                            : parseDecimalRatio(p.proposed_ratio_pct) >
                                parseDecimalRatio(p.current_ratio_pct)
                              ? 'num-pos'
                              : ''
                        }
                      >
                        {formatRatioPct(p.proposed_ratio_pct)}
                      </strong>
                    </td>
                    <td className="right mono">
                      {prob === null ? (
                        <span className="num-flat">Unavailable</span>
                      ) : (
                        <span className={prob >= 0.6 ? 'num-neg' : ''}>{prob.toFixed(2)}</span>
                      )}
                    </td>
                    <td className="mono">
                      <span>{p.as_of}</span>{' '}
                      <span style={{ color: 'var(--text-muted)', fontSize: 10 }}>r{p.revision}</span>
                    </td>
                    <td className="cell-wrap">
                      <div className="desk-reasons-list">
                        {formattedReasons.map((reason, idx) => (
                          <div key={idx} className="desk-reason-item">
                            <span>{reason.text}</span>
                            {reason.date && (
                              <span className="mono" style={{ color: 'var(--text-muted)', fontSize: 10 }}>
                                ({reason.date})
                              </span>
                            )}
                            {reason.sourceUrl && (
                              <a
                                href={reason.sourceUrl}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="desk-source-link"
                              >
                                Source <ExternalLink size={10} />
                              </a>
                            )}
                          </div>
                        ))}
                      </div>
                    </td>
                    <td className="cell-wrap">
                      <span className={`desk-status-pill status-${p.status}`}>{p.status}</span>
                      {decision && (
                        <div className="desk-decision-meta mono">
                          {decision.action === 'override'
                            ? `Override ${formatRatioPct(decision.ratio_pct)}`
                            : `Approved ${formatRatioPct(decision.ratio_pct)}`}
                          {decision.reason ? ` · ${decision.reason}` : ''}
                        </div>
                      )}
                    </td>
                    {role === 'maker' && (
                      <td className="right">
                        {canDecideRow ? (
                          <div className="desk-row-actions">
                            <button
                              type="button"
                              className="btn btn-xs"
                              disabled={inFlight}
                              onClick={() => void handleApproveProposal(p)}
                            >
                              Approve
                            </button>
                            <button
                              type="button"
                              className={`btn btn-xs ${editingProposal?.id === p.id ? 'active' : ''}`}
                              disabled={inFlight}
                              onClick={() => openOverrideEditor(p)}
                            >
                              <SlidersHorizontal size={10} /> Override
                            </button>
                          </div>
                        ) : (
                          <span className="num-flat">—</span>
                        )}
                      </td>
                    )}
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {nextProposalCursor && (
        <div className="desk-pagination-bar">
          <button
            type="button"
            className="btn btn-xs"
            disabled={loading || inFlight}
            onClick={() => void loadData({ appendProposals: true, cursor: nextProposalCursor })}
          >
            Load More Proposals
          </button>
        </div>
      )}

      {/* Batch Submission, Checker Review & Approved Policy Export */}
      <div className="desk-subpanel" data-testid="desk-batches-section">
        <div className="desk-subpanel-header">
          <span className="panel-title">Policy Change Batches ({batches.length})</span>
          <span className="panel-meta">
            Only checker-approved batches can be exported as policy packages
          </span>
        </div>
        {batches.length === 0 ? (
          <div className="desk-empty-inline">
            No batches yet. Maker decides proposals, creates a batch, and submits it for Checker
            approval.
          </div>
        ) : (
          <table className="k-table k-table-dense">
            <thead>
              <tr>
                <th>Batch</th>
                <th>Status</th>
                <th>Rev</th>
                <th>Checker Note</th>
                <th className="right">Workflow &amp; Policy Export</th>
              </tr>
            </thead>
            <tbody>
              {batches.map((b) => {
                const isSelfBatch = Boolean(
                  session?.actor.user_id && b.maker_id === session.actor.user_id
                );
                const batchPolicyId =
                  b.policy_version?.id ?? policyIdByBatchId[b.id] ?? null;
                const canExportThisBatch = canExportApprovedBatch({
                  batch: b,
                  role,
                  isStaleOffline,
                  callStatus: latestCallStatus,
                  callSnapshotId: latestCallSnapshotId,
                  callPolicyId: latestCallPolicyId,
                  batchPolicyId,
                });
                return (
                  <tr key={b.id}>
                    <td className="mono">{b.id.slice(0, 8)}</td>
                    <td>
                      <span className={`desk-status-pill status-${b.status}`}>{b.status}</span>
                    </td>
                    <td className="mono">r{b.revision}</td>
                    <td className="cell-wrap">
                      {b.checker_reason ? b.checker_reason : <span className="num-flat">—</span>}
                    </td>
                    <td className="right">
                      <div className="desk-row-actions">
                        {canMakerAct && b.status === 'draft' && (
                          <button
                            type="button"
                            className="btn btn-xs active"
                            disabled={inFlight}
                            onClick={() => void handleSubmitBatch(b)}
                          >
                            <Send size={10} /> Submit Batch
                          </button>
                        )}

                        {canCheckerAct && b.status === 'submitted' && !isSelfBatch && (
                          <>
                            <input
                              type="text"
                              className="k-input"
                              style={{ width: 150, height: 21, fontSize: 10.5 }}
                              placeholder="Checker note (optional)"
                              aria-label="Checker review reason"
                              value={reviewReasons[b.id] ?? ''}
                              onChange={(e) =>
                                setReviewReasons((prev) => ({ ...prev, [b.id]: e.target.value }))
                              }
                              disabled={inFlight}
                            />
                            <button
                              type="button"
                              className="btn btn-xs active"
                              disabled={inFlight}
                              onClick={() => void handleReviewBatch(b, 'approve')}
                            >
                              <Check size={10} /> Approve Batch
                            </button>
                            <button
                              type="button"
                              className="btn btn-xs"
                              disabled={inFlight}
                              onClick={() => void handleReviewBatch(b, 'reject')}
                            >
                              <X size={10} /> Reject Batch
                            </button>
                          </>
                        )}

                        {(role === 'maker' || role === 'checker') && (
                          <button
                            type="button"
                            className="btn btn-xs"
                            disabled={inFlight || !canExportThisBatch}
                            title={
                              b.status !== 'approved' && b.status !== 'exported'
                                ? 'Policy export requires Checker approval'
                                : !latestCallSnapshotId
                                  ? 'Waiting for matching call snapshot to finish recomputing'
                                  : 'Export approved policy + calls + SHA-256 manifest'
                            }
                            onClick={() => void handleExportBatch(b)}
                          >
                            <Download size={10} /> Export Policy
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
};

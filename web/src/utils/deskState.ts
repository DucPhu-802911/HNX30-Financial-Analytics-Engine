import type {
  BatchRow,
  CallPageResponse,
  CallRow,
  DecisionRow,
  DeskRole,
  ProposalReason,
  ProposalRow,
} from '../types/desk';

export interface FormattedProposalReason {
  text: string;
  date: string | null;
  sourceUrl: string | null;
}

export function findCurrentProposal(
  rows: ProposalRow[],
  draft: ProposalRow | null
): ProposalRow | null {
  if (!draft) return null;
  return (
    rows
      .filter(
        (row) =>
          row.ticker === draft.ticker &&
          row.exchange === draft.exchange &&
          (row.status === 'proposed' || row.status === 'decided')
      )
      .sort((a, b) => b.revision - a.revision)[0] ?? null
  );
}

/**
 * Rehydrate the latest persisted decision for each proposal matching its active revision.
 */
export function rehydrateCurrentDecisions(
  proposals: Array<Pick<ProposalRow, 'id' | 'revision'>>,
  decisions: DecisionRow[],
  existing?: Record<string, DecisionRow>
): Record<string, DecisionRow> {
  const revisionByProposal = new Map<string, number>();
  for (const prop of proposals) {
    revisionByProposal.set(prop.id, prop.revision);
  }

  const next: Record<string, DecisionRow> = {};
  if (existing) {
    for (const [propId, dec] of Object.entries(existing)) {
      const rev = revisionByProposal.get(propId);
      if (rev !== undefined && dec.proposal_revision === rev) {
        next[propId] = dec;
      }
    }
  }

  for (const dec of decisions) {
    const rev = revisionByProposal.get(dec.proposal_id);
    if (rev === undefined || dec.proposal_revision !== rev) continue;
    const prev = next[dec.proposal_id];
    if (!prev) {
      next[dec.proposal_id] = dec;
      continue;
    }
    const prevTime = Date.parse(prev.created_at || '');
    const decTime = Date.parse(dec.created_at || '');
    if (
      (Number.isFinite(decTime) && Number.isFinite(prevTime) && decTime > prevTime) ||
      (dec.created_at > prev.created_at && (!Number.isFinite(decTime) || !Number.isFinite(prevTime)))
    ) {
      next[dec.proposal_id] = dec;
    }
  }
  return next;
}

/**
 * Hydrate missing current decisions for all loaded non-proposed/non-superseded proposals
 * using bounded concurrent chunks with continuation until every loaded proposal is checked.
 */
export async function hydrateMissingDecisions(args: {
  proposals: ProposalRow[];
  initialHydrated: Record<string, DecisionRow>;
  chunkSize?: number;
  fetchByProposalId: (proposalId: string) => Promise<DecisionRow[]>;
  isCancelled?: () => boolean;
  onChunkHydrated?: (hydrated: Record<string, DecisionRow>) => void;
}): Promise<Record<string, DecisionRow>> {
  const {
    proposals,
    initialHydrated,
    chunkSize = 20,
    fetchByProposalId,
    isCancelled,
    onChunkHydrated,
  } = args;
  const boundedChunkSize = Math.max(1, Math.floor(chunkSize));
  let hydrated = initialHydrated;
  const missingProps = proposals.filter(
    (p) =>
      p.status !== 'proposed' &&
      p.status !== 'superseded' &&
      !hydrated[p.id]
  );

  for (let offset = 0; offset < missingProps.length; offset += boundedChunkSize) {
    if (isCancelled?.()) return hydrated;
    const chunk = missingProps.slice(offset, offset + boundedChunkSize);
    const chunkResults = await Promise.all(
      chunk.map((p) => fetchByProposalId(p.id).catch(() => []))
    );
    if (isCancelled?.()) return hydrated;
    const extraDecisions = chunkResults.flat();
    if (extraDecisions.length > 0) {
      hydrated = rehydrateCurrentDecisions(proposals, extraDecisions, hydrated);
      onChunkHydrated?.(hydrated);
    }
  }
  return hydrated;
}

export function mergeCallRows(
  previous: CallPageResponse | null,
  rows: CallRow[],
  next: CallPageResponse,
  append: boolean
): CallRow[] {
  if (!append || next.status === 'recomputing') return next.items;
  if (
    !previous ||
    previous.workspace_id !== next.workspace_id ||
    previous.snapshot_id !== next.snapshot_id ||
    previous.policy_id !== next.policy_id
  ) {
    throw new Error('Call snapshot changed while paging. Refresh to load the current policy.');
  }
  return Array.from(
    new Map([...rows, ...next.items].map((row) => [row.account_id, row])).values()
  );
}

export function canExportApprovedBatch(args: {
  batch: Pick<BatchRow, 'id' | 'base_policy_id' | 'status'>;
  role: DeskRole;
  isStaleOffline: boolean;
  callStatus: 'ready' | 'recomputing';
  callSnapshotId: string | null;
  callPolicyId: string | null;
  batchPolicyId: string | null;
}): boolean {
  const {
    batch,
    role,
    isStaleOffline,
    callStatus,
    callSnapshotId,
    callPolicyId,
    batchPolicyId,
  } = args;
  if (batch.status !== 'approved' && batch.status !== 'exported') return false;
  if (role !== 'maker' && role !== 'checker') return false;
  if (isStaleOffline) return false;
  if (callStatus !== 'ready' || !callSnapshotId || !callPolicyId) return false;
  // An approved batch always produces a child policy distinct from its base_policy_id.
  if (callPolicyId === batch.base_policy_id) return false;
  if (batchPolicyId && batchPolicyId !== callPolicyId) return false;
  return true;
}

function isSafeHttpUrl(url: unknown): string | null {
  if (typeof url !== 'string') return null;
  const trimmed = url.trim();
  return trimmed.startsWith('https://') || trimmed.startsWith('http://') ? trimmed : null;
}

export function formatProposalReasons(
  reasons: ProposalReason[] | null | undefined
): FormattedProposalReason[] {
  if (!Array.isArray(reasons)) return [];
  const out: FormattedProposalReason[] = [];
  for (const reason of reasons) {
    if (!reason || typeof reason !== 'object') continue;
    const code = String(reason.code ?? '').trim().toLowerCase();

    if (code === 'evidence_coverage') {
      if (reason.complete === true) continue;
      out.push({
        text: 'Incomplete evidence coverage (risk-increasing changes blocked)',
        date: null,
        sourceUrl: null,
      });
      continue;
    }

    const dateStr =
      (typeof reason.announce_date === 'string' && reason.announce_date.trim()) ||
      (typeof reason.event_date === 'string' && reason.event_date.trim()) ||
      null;
    const sourceUrl = isSafeHttpUrl(reason.source_url);

    let text = '';
    if (reason.label && String(reason.label).trim()) {
      text = String(reason.label).trim();
    } else if (reason.message && String(reason.message).trim()) {
      text = String(reason.message).trim();
    } else if (reason.reason_text && String(reason.reason_text).trim()) {
      text = String(reason.reason_text).trim();
    } else if (code === 'disclosure') {
      const evType = reason.event_type ? String(reason.event_type).trim() : 'disclosure';
      const det = reason.detail ? String(reason.detail).trim() : '';
      text = det ? `${evType}: ${det}` : evType;
    } else if (reason.detail && String(reason.detail).trim()) {
      text = String(reason.detail).trim();
    } else if (reason.text && String(reason.text).trim()) {
      text = String(reason.text).trim();
    } else if (code === 'model_factors' && Array.isArray(reason.top_reasons)) {
      const parts = reason.top_reasons
        .slice(0, 3)
        .filter((tr) => tr && typeof tr.feature === 'string' && tr.feature.trim())
        .map((tr) => {
          const contrib =
            typeof tr.contribution === 'number'
              ? ` (${tr.contribution >= 0 ? '+' : ''}${tr.contribution.toFixed(3)})`
              : '';
          return `${tr.feature}${contrib}`;
        });
      if (parts.length === 0) continue;
      text = `Model factors: ${parts.join(', ')}`;
    } else if (code === 'risk_factors') {
      const bits: string[] = [];
      if (reason.risk_tier) bits.push(`Tier ${reason.risk_tier}`);
      if (typeof reason.risk_score === 'number') bits.push(`Score ${reason.risk_score.toFixed(1)}`);
      if (bits.length === 0) continue;
      text = `Risk factors: ${bits.join(' · ')}`;
    } else if (reason.feature) {
      const contrib =
        typeof reason.contribution === 'number'
          ? ` (${reason.contribution >= 0 ? '+' : ''}${reason.contribution.toFixed(3)})`
          : '';
      text = `${reason.feature}${contrib}`;
    } else {
      text = String(reason.code ?? reason.category ?? 'rule');
    }

    out.push({ text, date: dateStr, sourceUrl });
  }
  return out;
}

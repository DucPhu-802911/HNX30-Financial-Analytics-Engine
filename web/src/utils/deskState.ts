import type { CallPageResponse, CallRow, ProposalRow } from '../types/desk';

export function findCurrentProposal(rows: ProposalRow[], draft: ProposalRow | null): ProposalRow | null {
  if (!draft) return null;
  return rows.filter((row) => row.ticker === draft.ticker && row.exchange === draft.exchange &&
    (row.status === 'proposed' || row.status === 'decided'))
    .sort((a, b) => b.revision - a.revision)[0] ?? null;
}

export function mergeCallRows(
  previous: CallPageResponse | null,
  rows: CallRow[],
  next: CallPageResponse,
  append: boolean
): CallRow[] {
  if (!append || next.status === 'recomputing') return next.items;
  if (!previous || previous.workspace_id !== next.workspace_id ||
    previous.snapshot_id !== next.snapshot_id || previous.policy_id !== next.policy_id) {
    throw new Error('Call snapshot changed while paging. Refresh to load the current policy.');
  }
  return Array.from(new Map([...rows, ...next.items].map((row) => [row.account_id, row])).values());
}
